#!/usr/bin/env python3
"""jarvis-skill — Jarvis's muscle memory: a task it did once with AI becomes a recipe it replays for free.

  jarvis-skill learn <job>            turn a finished job into a skill (Sonnet, lean, ~$0.03) -> pending
  jarvis-skill list                   approved + pending skills
  jarvis-skill show <name>            what it does + the script
  jarvis-skill approve <name>         keep it (The owner's OK): becomes a Claude skill Jarvis can use
  jarvis-skill reject <name>          throw a pending one away
  jarvis-skill test [name|--all] [--triggers] [--report]   replay tests + "does the right skill trigger?" evals
  jarvis-skill run <name> [args...]   replay it (no AI, seconds). Exit 0 = worked, 3 = the check failed
                                      (page changed?) -> do the task with AI again and re-learn.

Layout (Anthropic "skills" format): skills/learned/<name>/SKILL.md + scripts/run.sh, symlinked to
~/.claude/skills/jarvis-<name> so every Claude session (and the orb) sees only its name + description
until it's needed (progressive disclosure). Pending skills wait in skills/learned/_pending/.
Safety: a skill's run.sh runs in a sandbox (brakes/jarvis_sandbox.py: nothing on disk is writable, the home
folder is hidden) under a RESTRICTED shell whose PATH holds only: jarvis-browser (without --confirmed),
jarvis-hands, jarvis-open, jarvis-play, jarvis-media, jarvis-senses and text filters (grep, sed, head, tail,
tr, cut, wc, sort, uniq, date, sleep, basename, dirname). No other program can be started, PATH can't be
changed, output can't be redirected to files. A static check (when learned and before every run) is the
second layer. Only skills the owner approved can run.
"""
import json, os, re, shutil, subprocess, sys, tempfile
from datetime import datetime
from pathlib import Path

os.umask(0o077)
HOME = Path.home()
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "brakes"))
import jarvis_brakes as brakes  # noqa: E402  (its shell reader)
import jarvis_sandbox as sandbox  # noqa: E402
LEARNED = REPO / "skills/learned"
PENDING = LEARNED / "_pending"
CSKILLS = HOME / ".claude/skills"
JOBS = HOME / ".local/state/jarvis/jobs"
LOG = HOME / ".local/state/jarvis/skills.log"
CLAUDE = shutil.which("claude") or str(HOME / ".local/bin/claude")
PA = str(HOME / ".local/bin/pa-remind")

JARVIS_TOOLS = ["jarvis-browser", "jarvis-hands", "jarvis-open", "jarvis-play", "jarvis-media", "jarvis-senses"]
FILTERS = ["grep", "sed", "head", "tail", "tr", "cut", "wc", "sort", "uniq", "date", "sleep", "basename", "dirname"]
BUILTINS = {"echo", "printf", "test", "[", "[[", "exit", "set", "local", "shift", "read", "true", "false", "return", "break",
            "continue", ":", "let", "declare", "unset", "wait", "fail", "check", "usage"}
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
BANNED = re.compile(r"--confirmed|\bsudo\b|\beval\b|\bexec\b|\bsource\b|`|\bPATH\s*=|\bBASH_ENV\b|\bENV\s*=|\bSHELL\s*=|"
                    r"\bsed\b[^|;\n]*\s-\w*i|/dev/tcp|\bset\s+\+r\b|\benable\b|\bhash\b")
NEVER_CMDS = {"rm", "mv", "cp", "dd", "chmod", "chown", "curl", "wget", "ssh", "scp", "nc", "find", "xargs", "tee", "python",
              "python3", "perl", "ruby", "node", "bash", "sh", "zsh", "dash", "env", "nohup", "systemd-run", "systemctl",
              "crontab", "at", "gdbus", "dbus-send", "xdg-open", "mkdir", "ln", "kill", "pkill", "git", "pip", "npm", "command",
              "builtin", "jarvis-job", "jarvis-plan", "jarvis-skill", "jarvis-later", "jarvis-dream", "jarvis-outbox", "pa-remind"}

LEARN_PROMPT = """You turn a task that an AI agent just did on the owner's laptop into a REUSABLE RECIPE (a bash script) that replays it next time with NO AI.
Tools the script may use (already on PATH):
- jarvis-browser open URL [--new] | click "<exact label>" | fill "<field label>" "value" | page --text N | tabs | tab ID | back | close
  (click/fill by LABEL, never by number — numbers change). `jarvis-browser page --text 4000` prints title, url, items, text.
- jarvis-open <app|url|folder>, jarvis-play youtube "<what>", jarvis-media play|pause|next, jarvis-senses wait download.done --timeout S
- jarvis-hands look/click X Y/type/key — AVOID (coordinates break); only if there is truly no other way.
- text helpers only: grep, sed (no -i), head, tail, tr, cut, wc, sort, uniq, date, sleep, basename, dirname, echo, printf, test.
  `jarvis-browser urlencode "text"` prints text safe to put in a URL (always use it for search queries).
The script runs in a locked-down shell: NO other programs exist (no python, curl, rm, mv, cp, mkdir, find, ls, cat),
no `>` redirection to files, no `cd`, no changing PATH, no reading or writing files. It can only drive the tools above.
Rules: `set -u` at the top. Parameters as $1, $2… with a usage line. Use --new tabs so his tab is untouched. After the main actions, CHECK the result
(e.g. `jarvis-browser page --text 3000 | grep -qi "<expected>" || { echo "CHECK FAILED: <why>"; exit 3; }`). Print one short line saying what was done.
NEVER use --confirmed, sudo, eval, exec, backticks (use $(...)), or `>`. Never handle passwords, payments or sending messages.
The CHECK must prove the real result (e.g. a results list or a confirmation text that is NOT just the user's own input echoed back).
Decide first if it's worth it: one-off tasks, code/project work, or tasks whose steps depend on judgment each time are NOT reusable.

Output ONE JSON object only:
{"reusable": true|false, "why": "short", "name": "kebab-case-2-4-words", "description": "Use when the owner asks to … (one sentence, says WHEN to use it and what it does)",
 "params": ["what $1 is", ...], "example": "jarvis-skill run <name> \\"...\\"", "script": "#!/usr/bin/env bash\\nset -u\\n...",
 "tests": {"runs": [{"args": ["a DIFFERENT realistic value than the original task"], "expect": "regex the output must contain"}],
           "triggers": ["3 different ways the owner might ask for this"], "non_triggers": ["3 similar-sounding requests this skill must NOT handle"]}}"""


def log(line):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")


def check_script(script):
    """Static check (second layer; the sandbox + restricted shell at run time is the first).
    Reads the script the way a shell does: every command that would run must be an allowed tool or a builtin."""
    bad = BANNED.search(script)
    if bad:
        return f"banned: {bad.group(0).strip()}"
    funcs = set(re.findall(r"^\s*(?:function\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\(\)", script, re.M))
    body = "\n".join(re.sub(r"^(\s*)[\w*?|\"'.\-\[\]]+\)(?=\s|$)", r"\1", l)          # case arms: `pattern)` is not a command
                     for l in script.splitlines() if not l.strip().startswith("#"))
    try:
        cmds = brakes.simple_commands(body)
    except Exception as e:
        return f"can't read the script ({type(e).__name__})"
    allowed = set(JARVIS_TOOLS) | set(FILTERS) | BUILTINS | funcs
    for av, _ in cmds:
        raw0 = av[0] if av else ""
        if raw0 in ("for", "case", "select", "function", "in", "do", "done", "esac", ";;") or raw0.endswith(")") or raw0 in funcs:
            continue                                 # loop headers, case arms, function definitions
        if any(w and set(w) <= set("<>&") and ">" in w for w in av):
            return "writing to a file with > is not allowed"
        a = [w for w in av if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w) and w not in brakes.KEYWORDS]
        if not a:
            continue
        w = a[0]
        if w.startswith(("$", "\"", "'")) or "/" in w:
            return f"command not allowed: {w} (a command must be named directly, without a path or a variable)"
        if w in NEVER_CMDS or w not in allowed:
            return f"command not allowed: {w}"
        if w == "sort" and (brakes.short_flags(a[1:], "o") or any(x.startswith("--output") for x in a[1:])):
            return "writing to a file with sort -o is not allowed"
        if w == "uniq" and len([x for x in a[1:] if not x.startswith("-")]) > 1:
            return "writing to a file with uniq IN OUT is not allowed"
        if w == "jarvis-hands" and len(a) > 1 and a[1] in ("arm", "hold", "stop"):
            return f"command not allowed: jarvis-hands {a[1]}"
    return None


def make_bin(d):
    """The only programs a skill can start. Each is a tiny wrapper that restores a normal PATH for the tool itself."""
    path = f"{HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin"
    for t in JARVIS_TOOLS:
        real = shutil.which(t) or str(HOME / ".local/bin" / t)
        extra = "JARVIS_NO_CONFIRMED=1 " if t in ("jarvis-browser", "jarvis-hands") else ""
        (d / t).write_text(f'#!/bin/sh\nPATH="{path}" {extra}exec "{real}" "$@"\n')
    for t in FILTERS:
        real = shutil.which(t, path="/usr/bin:/bin")
        if real:
            flag = " --sandbox" if t == "sed" else ""               # GNU sed: no e/r/w commands
            (d / t).write_text(f'#!/bin/sh\nexec "{real}"{flag} "$@"\n')
    for f in d.iterdir():
        f.chmod(0o755)


def run_script(script_path, args, timeout=300):
    """Run a skill's run.sh: sandbox (read-only disk, hidden home) + restricted bash + allow-listed PATH."""
    if not sandbox.available():
        return 126, "the skill sandbox (bubblewrap) is not available — sudo apt install bubblewrap"
    base = HOME / ".cache/jarvis"
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="skill-bin-", dir=base) as td:
        os.chmod(td, 0o755)
        make_bin(Path(td))
        keep = {k: os.environ[k] for k in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "WAYLAND_DISPLAY", "DISPLAY", "LANG",
                                           "XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE") if k in os.environ}
        env = {**keep, "PATH": td, "HOME": str(HOME), "JARVIS_SANDBOX": "skill"}
        cmd = sandbox.skill_argv(ro=[td]) + ["/bin/bash", "--restricted", "--noprofile", "--norc", str(script_path), *args]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return 124, f"the skill ran longer than {timeout} s and was stopped"
        return p.returncode, (p.stdout + p.stderr).strip()


def find_job(q):
    ds = sorted(JOBS.iterdir(), key=lambda d: d.stat().st_mtime, reverse=True) if JOBS.exists() else []
    for d in ds:
        if d.name == q or q.lower() in d.name.lower():
            return d
    sys.exit(f"no job matches '{q}'")


def skill_dir(name):
    if not NAME.fullmatch(name):
        sys.exit(f"bad skill name '{name}'")
    for base in (LEARNED, PENDING):
        if (base / name).is_dir():
            return base / name
    sys.exit(f"no skill named '{name}'")


# ---------------- learn ----------------
def cmd_learn(a):
    d = find_job(a[0])
    meta = json.loads((d / "meta.json").read_text())
    if meta.get("status") != "done":
        sys.exit(f"job is {meta.get('status')} — only finished jobs can be learned")
    trace = (d / "trace.jsonl").read_text() if (d / "trace.jsonl").exists() else ""
    if not trace.strip():
        sys.exit("this job has no action trace (made before muscle memory existed)")
    steps = []
    for line in trace.splitlines():
        try:
            t = json.loads(line)
        except Exception:
            continue
        inp = t.get("input") or {}
        if t.get("tool") == "Bash":
            steps.append("$ " + str(inp.get("command", ""))[:500])
        elif t.get("tool") == "Read" and ("look.png" in str(inp) or "zoom.png" in str(inp)):
            steps.append("(looked at the screen)")
        else:
            steps.append(f"[{t.get('tool')}] {json.dumps(inp, ensure_ascii=False)[:200]}")
    prompt = (f"TASK he asked for: {meta['task']}\n\nWHAT THE AGENT DID (in order):\n" + "\n".join(steps[-80:]) +
              f"\n\nRESULT it reported: {meta.get('summary', '')[:800]}")
    p = subprocess.run([CLAUDE, "-p", prompt, "--model", "sonnet", "--system-prompt", LEARN_PROMPT, "--tools", "",
                        "--strict-mcp-config", "--setting-sources", "", "--output-format", "json", "--no-session-persistence"],
                       capture_output=True, text=True, timeout=300)
    try:
        d_out = json.loads(p.stdout)
        res = json.loads(re.search(r"\{.*\}", d_out.get("result", ""), re.S).group(0))
    except Exception:
        sys.exit("learning failed: " + (p.stdout + p.stderr)[-300:])
    cost = d_out.get("total_cost_usd", 0)
    if not res.get("reusable"):
        log(f"NOT-REUSABLE job={d.name} ({res.get('why')}) ${cost:.3f}")
        print(f"not worth a recipe: {res.get('why')}"); return
    name = re.sub(r"[^a-z0-9-]+", "-", res.get("name", "skill").lower()).strip("-")[:40]
    why_bad = check_script(res.get("script", ""))
    if why_bad:
        log(f"REJECTED-UNSAFE {name}: {why_bad}")
        (LOG.parent / "skills-rejected.sh").write_text(res.get("script", ""))
        print(f"recipe rejected by the safety check ({why_bad})"); return
    sd = PENDING / name
    (sd / "scripts").mkdir(parents=True, exist_ok=True)
    (sd / "scripts/run.sh").write_text(res["script"].rstrip() + "\n")
    os.chmod(sd / "scripts/run.sh", 0o755)
    params = "\n".join(f"- `${i + 1}`: {x}" for i, x in enumerate(res.get("params", []))) or "- none"
    (sd / "SKILL.md").write_text(f"""---
name: jarvis-{name}
description: {res['description']} Learned by Jarvis from a real task; replays with no AI.
---

# {name} (Jarvis muscle memory)

Run it — don't redo the task by hand:

```
{res.get('example') or f'jarvis-skill run {name}'}
```

Parameters:
{params}

- Exit 0 = done (it prints what it did). Exit 3 = its check failed (the site/app changed): do the task the normal way
  (hands job / jarvis-browser), then `jarvis-skill learn <that job>` to refresh this recipe.
- Learned {datetime.now():%Y-%m-%d} from job `{d.name}`: {meta['task'][:200]}
""")
    if isinstance(res.get("tests"), dict):
        (sd / "tests.json").write_text(json.dumps(res["tests"], indent=1, ensure_ascii=False))
    log(f"LEARNED (pending) {name} from {d.name} ${cost:.3f}")
    print(f"learned '{name}' (pending your OK): {res['description']}")
    if "--quiet" not in a:
        subprocess.run([PA, "notify", f"🧠 Jarvis learned: {name}", f"{res['description']} Keep it?", "--speak"],
                       timeout=60, capture_output=True)


# ---------------- manage ----------------
def cmd_list(_a):
    for base, tag in ((LEARNED, "ready"), (PENDING, "waiting for your OK")):
        if not base.exists():
            continue
        for sd in sorted(x for x in base.iterdir() if x.is_dir() and x.name != "_pending"):
            desc = re.search(r"^description: (.+)$", (sd / "SKILL.md").read_text(), re.M)
            print(f"[{tag}] {sd.name} — {desc.group(1)[:140] if desc else ''}")
    if not LEARNED.exists() or not any(LEARNED.iterdir()):
        print("no learned skills yet")


def cmd_show(a):
    sd = skill_dir(a[0])
    print((sd / "SKILL.md").read_text() + "\n--- scripts/run.sh ---\n" + (sd / "scripts/run.sh").read_text())


def cmd_approve(a):
    if os.environ.get("JARVIS_SANDBOX") or os.environ.get("JARVIS_WORK_DIR"):
        sys.exit("refused: only the owner approves learned skills")
    sd = PENDING / a[0]
    if not NAME.fullmatch(a[0]) or not sd.is_dir():
        sys.exit(f"no pending skill '{a[0]}'")
    dst = LEARNED / a[0]
    if dst.exists():
        shutil.rmtree(dst)                                 # re-learned version replaces the old one
    shutil.move(str(sd), str(dst))
    CSKILLS.mkdir(parents=True, exist_ok=True)
    link = CSKILLS / f"jarvis-{a[0]}"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(dst)
    log(f"APPROVED {a[0]}")
    print(f"kept '{a[0]}' — Jarvis will replay it from now on")


def cmd_reject(a):
    sd = PENDING / a[0]
    if not NAME.fullmatch(a[0]) or not sd.is_dir():
        sys.exit(f"no pending skill '{a[0]}'")
    shutil.rmtree(sd); log(f"REJECTED {a[0]}"); print(f"threw away '{a[0]}'")


def cmd_run(a):
    if not NAME.fullmatch(a[0]):                   # no paths: `_pending/<name>` must never run
        sys.exit(f"no approved skill '{a[0]}'")
    sd = LEARNED / a[0]
    if not sd.is_dir():
        sys.exit(f"no approved skill '{a[0]}'" + (" (it's waiting for the owner's OK)" if (PENDING / a[0]).is_dir() else ""))
    script = (sd / "scripts/run.sh").read_text()
    why_bad = check_script(script)
    if why_bad:
        sys.exit(f"refusing to run: {why_bad}")
    t0 = datetime.now()
    code, out = run_script(sd / "scripts/run.sh", a[1:])
    secs = (datetime.now() - t0).total_seconds()
    log(f"RUN {a[0]} {a[1:]} exit={code} {secs:.1f}s")
    print(out[-1500:] or "(no output)")
    sys.exit(code)


def main():
    a = sys.argv[1:]
    if a and a[0] == "test":                       # tests live in skill_tests.py (replay + trigger evals)
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import skill_tests
        return skill_tests.main(a[1:])
    fn = {"learn": cmd_learn, "list": cmd_list, "show": cmd_show, "approve": cmd_approve,
          "reject": cmd_reject, "run": cmd_run}.get(a[0] if a else "")
    if not fn or (a[0] not in ("list",) and len(a) < 2):
        print(__doc__); sys.exit(1)
    fn(a[1:])


if __name__ == "__main__":
    main()
