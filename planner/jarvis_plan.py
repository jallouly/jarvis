#!/usr/bin/env python3
"""jarvis-plan — Jarvis's planner brain: a big model plans a mission, Jarvis runs the steps with the right workers.

  jarvis-plan start [--go] "goal"     plan it (Fable 5.2, ~1 min) -> speaks the plan and waits for "go"
                                      (--go: start as soon as the plan is ready)
  jarvis-plan show <m>                the plan, step by step
  jarvis-plan go <m>                  approve and run it
  jarvis-plan answer <m> "text"       answer the planner's questions (it re-plans)
  jarvis-plan done <m> <step> ["note"]  you finished a step that was yours (buy/plug in/sign in…)
  jarvis-plan list [--json]           missions (active first)
  jarvis-plan status <m>              progress of each step
  jarvis-plan stop <m>                stop the mission and its running jobs
  jarvis-plan resume <m>              restart the runner of a mission that was interrupted (reboot, crash)

Workers per step: claude (Claude Code job, Sonnet/Opus) · agy (Antigravity, his subscription) ·
hands (screen + Brave control) · you (only the owner can do it). Steps run in order of their
dependencies, two at a time at most (never two in the same folder, one hands step at a time).
A failed step (or a Verify step that reports FAIL) makes the planner re-plan (max 2 times). Workers never
push/deploy/send/buy on their own — those pause the mission ("needs your OK") until the owner clicks Approve
(`jarvis-job approve <job>`).
State: ~/.local/state/jarvis/missions/<id>/
"""
import fcntl, json, os, re, shutil, signal, subprocess, sys, time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

os.umask(0o077)
HOME = Path.home()
ROOT = HOME / ".local/state/jarvis/missions"
JOBS = HOME / ".local/state/jarvis/jobs"
CLAUDE = shutil.which("claude") or str(HOME / ".local/bin/claude")
JOB = str(HOME / ".local/bin/jarvis-job")
PA = str(HOME / ".local/bin/pa-remind")
PLANNER = os.environ.get("JARVIS_PLANNER_MODEL", "fable")
FALLBACK = "opus"
MAX_PAR, MAX_REPLANS, MAX_STEPS, MAX_RESUMES = 2, 2, 12, 3

PLANNER_PROMPT = """You are the PLANNER BRAIN of JARVIS, the personal assistant of its owner (who they are and how to address them: see the memory folder). The owner wants things DONE, not explained.
You turn his goal into a short plan that other workers execute. You do not do the work yourself.

Laptop: Ubuntu, GNOME Wayland, Brave browser, no sudo for workers. Folders: ~/Claude Projects/<name> = projects built with Claude (new projects go here), ~/Projects = the owner's own code, ~/Downloads. The memory folder lists known projects and their paths.

WORKERS (pick the cheapest that can do the step well):
- agy: Antigravity (Gemini, his subscription = free for him). Edits/creates files only, NO shell. Best for well-defined chunks: a page, a component, a document, boilerplate, tests, docs.
- claude: Claude Code job (model sonnet by default, "opus" only for hard design/debugging). Has a shell: installs (pip/npm/uv, no sudo), downloads, runs tests, debugging, research + writing, anything needing judgment or many files.
- hands: operates his real screen and Brave (reads/clicks/fills web pages, desktop apps). For things that only exist in a GUI or website (web forms, dashboards, app settings he asked for). Slow-ish: use only when no API/CLI route exists.
- you: only the owner can do it — buying, physically plugging/building, typing passwords/2FA, decisions with money. Make it a clear instruction.

RULES: Fewest steps that get it done (usually 2–6, max 12). Each step's "task" must be self-contained: goal, exact folder/files, constraints, what done looks like — the worker sees only that plus earlier steps' results. Steps that touch the same folder must be ordered with "after". Never plan to push, deploy, publish, send messages/emails or spend money without a "you" approval step right before it. No sudo. Physical things (drones, hardware): plan research, design, parts list, software/config — real-world assembly is a "you" step.
You may look around first (Read/Glob/Grep his folders, WebSearch) — at most 6 lookups, be quick.
GRILL FIRST (shared understanding before building): list the 2–4 design decisions that most change the result (who it's for, must-have features, where it runs, style, data…). For each give YOUR recommended answer and plan with it — he will confirm or change them by voice before "go". Skip obvious ones; tiny goals need none.
Only if you can't even pick sensible defaults, return no steps and 1–3 short "questions".
VERIFY: build steps must end by proving they work (tests/typecheck/build, or serving web pages on 127.0.0.1 and checking them with `jarvis-browser`). Always end with a "Verify" step (worker claude, fresh eyes) that checks the whole result against the goal, fixes small problems, and reports PASS/FAIL with evidence.

OUTPUT: only one JSON object, no markdown fence:
{"title": "2-4 words", "summary": "2 short spoken sentences: what you'll build and how", "questions": [],
 "decisions": [{"q": "short question", "pick": "your recommended answer"}],
 "cost": "rough Claude cost/time in words", "steps": [{"id": "s1", "title": "short", "worker": "claude|agy|hands|you", "model": "sonnet|opus", "dir": "absolute or ~ path", "task": "...", "after": []}]}"""

REPLAN_PROMPT = """The mission is running and something changed. Return the SAME JSON format, but "steps" = ONLY the remaining steps (new ids like r1, r2…) that should replace every step not yet done. Keep what was done. If the goal can't be reached, return "steps": [] and explain in "summary"."""


# ---------------- storage ----------------
def now_iso():
    return datetime.now().isoformat(timespec="seconds")


def mdir(mid):
    return ROOT / mid


@contextmanager
def locked(mid):
    """One writer at a time: the runner and the commands (done/answer/stop) all change mission.json."""
    with open(mdir(mid) / ".lock", "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def load(mid):
    return json.loads((mdir(mid) / "mission.json").read_text())


def update(mid, fn=None, **fields):
    with locked(mid):
        m = load(mid)
        if fn:
            fn(m)
        m.update(fields)
        save(m)
        return m


def save(m):
    m["updated"] = now_iso()
    p = mdir(m["id"]) / "mission.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(m, indent=1, ensure_ascii=False))
    tmp.replace(p)


def log(mid, line):
    with (mdir(mid) / "events.log").open("a") as f:
        f.write(f"{datetime.now():%H:%M:%S} {line}\n")


def notify(title, body, speak=True):
    subprocess.run([PA, "notify", title, body] + (["--speak"] if speak else []), timeout=60,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def alive(pid):
    try:
        os.kill(pid, 0); return True
    except (OSError, TypeError):
        return False


def missions():
    if not ROOT.exists():
        return []
    out = []
    for d in ROOT.iterdir():
        try:
            m = json.loads((d / "mission.json").read_text())
        except Exception:
            continue
        if m["status"] == "planning" and not alive(m.get("pid")):
            m = update(m["id"], status="failed", note="planner stopped unexpectedly")
        elif m["status"] in ("running", "needs-you") and m.get("steps") and not alive(m.get("pid")):
            # the runner died (reboot, crash): everything it needs is on disk, so carry on (a few times at most)
            if m.get("resumes", 0) < MAX_RESUMES and not os.environ.get("JARVIS_SANDBOX"):
                m = update(m["id"], resumes=m.get("resumes", 0) + 1)
                log(m["id"], f"RESUME #{m['resumes']} (runner was gone)"); spawn(m["id"], "run")
            elif m["status"] == "running":
                m = update(m["id"], status="failed", note="runner stopped unexpectedly")
        out.append(m)
    order = {"needs-you": 0, "running": 1, "planning": 2, "awaiting-go": 3, "done": 4, "failed": 5, "stopped": 6}
    out.sort(key=lambda m: m.get("updated", ""), reverse=True)
    return sorted(out, key=lambda m: order.get(m["status"], 9))


def find(q):
    ms = missions()
    for m in ms:
        if m["id"] == q:
            return m
    hits = [m for m in ms if q.lower() in (m.get("title", "") + " " + m["id"] + " " + m["goal"]).lower()]
    if not hits:
        sys.exit(f"no mission matches '{q}'")
    return hits[0]


# ---------------- the planner (lean claude -p: custom system prompt, few tools) ----------------
def ask_planner(prompt, mid):
    for model in (PLANNER, FALLBACK):
        p = subprocess.run([CLAUDE, "-p", prompt, "--model", model, "--system-prompt", PLANNER_PROMPT,
                            "--tools", "Read,Glob,Grep,WebSearch,WebFetch", "--strict-mcp-config",
                            "--setting-sources", "", "--output-format", "json", "--no-session-persistence"],
                           cwd=str(HOME), capture_output=True, text=True, timeout=600)
        try:
            d = json.loads(p.stdout)
        except Exception:
            log(mid, f"planner {model} bad output: {(p.stdout + p.stderr)[-300:]}"); continue
        log(mid, f"planner {model}: ${d.get('total_cost_usd', 0):.3f}, {d.get('num_turns')} turns")
        text = d.get("result") or ""
        mm = re.search(r"\{.*\}", text, re.S)
        if not mm:
            log(mid, f"planner {model} gave no JSON: {text[:300]}"); continue
        try:
            plan = json.loads(mm.group(0))
        except json.JSONDecodeError as e:
            log(mid, f"planner JSON error {e}"); continue
        plan["_cost"] = d.get("total_cost_usd", 0)
        return plan
    raise RuntimeError("planner failed (see events.log)")


def clean_steps(steps, prefix_ids=()):
    out, ids = [], set(prefix_ids)
    for i, s in enumerate(steps[:MAX_STEPS]):
        sid = str(s.get("id") or f"s{i + 1}")
        w = s.get("worker", "claude")
        out.append({"id": sid, "title": s.get("title", sid)[:60], "worker": w if w in ("claude", "agy", "hands", "you") else "claude",
                    "model": s.get("model") if s.get("model") in ("sonnet", "opus") else "sonnet",
                    "dir": os.path.expanduser(s.get("dir") or "~"), "task": s.get("task", ""),
                    "after": [a for a in s.get("after", []) if a in ids or a in {x.get("id") for x in steps}],
                    "status": "pending", "job": None, "summary": "",
                    "verify": bool(w == "claude" and re.search(r"\bverif|\bqa\b|\bfinal check", s.get("title", ""), re.I))})
        ids.add(sid)
    for s in out:
        s["after"] = [a for a in s["after"] if a != s["id"]]
    if has_cycle(out, set(prefix_ids)):          # the planner made steps wait on each other: run them in listed order
        for i, s in enumerate(out):
            s["after"] = [out[i - 1]["id"]] if i else []
    return out


def has_cycle(steps, done_ids=frozenset()):
    left = {s["id"]: {a for a in s["after"] if a not in done_ids} for s in steps}
    while left:
        free = [i for i, deps in left.items() if not (deps & left.keys())]
        if not free:
            return True
        for i in free:
            del left[i]
    return False


VERIFY_TASK = ("Check the whole mission result with fresh eyes against the goal. Run its tests/build/typecheck if any; "
               "for web pages serve the folder on 127.0.0.1 with a free port between 8800 and 8899 (8765/8766 belong to Jarvis) and use `jarvis-browser open … --new`, "
               "`page`, `fill`, `click` to try the main flow like the owner would, then `jarvis-browser close`. Fix small problems "
               "yourself. Your final message MUST start with the single word PASS or FAIL, then the evidence (what you tried, what happened).")


def ensure_verify(steps):
    """Every mission that builds something ends with a fresh-context verification step."""
    builds = [s for s in steps if s["worker"] in ("claude", "agy")]
    if not builds or any(re.search(r"verif|\bcheck|\btest|\bqa\b", s["title"], re.I) and s["worker"] == "claude" for s in steps):
        return steps
    steps.append({"id": "verify", "title": "Verify it works", "worker": "claude", "model": "sonnet", "dir": builds[-1]["dir"],
                  "task": VERIFY_TASK, "after": [s["id"] for s in steps if s["worker"] != "you"],
                  "status": "pending", "job": None, "summary": "", "verify": True})
    return steps


def plan_text(m):
    lines = [f"{m.get('title') or m['goal']} [{m['status']}] — {m.get('summary', '')}"]
    if m.get("questions"):
        lines.append("QUESTIONS: " + " | ".join(m["questions"]))
    for d in m.get("decisions") or []:
        lines.append(f"decided: {d.get('q')} → {d.get('pick')}")
    if m.get("cost"):
        lines.append(f"cost: {m['cost']}")
    for i, s in enumerate(m.get("steps", []), 1):
        dep = f" (after {', '.join(s['after'])})" if s["after"] else ""
        lines.append(f"{i}. [{s['status']}] {s['id']} {s['title']} — {s['worker']}{'/' + s['model'] if s['worker'] == 'claude' else ''}{dep}")
        if s.get("summary"):
            lines.append(f"     → {s['summary'][:200]}")
    return "\n".join(lines)


# ---------------- runner (detached) ----------------
def phase_plan(m, extra=""):
    update(m["id"], status="planning")
    prompt = f"GOAL from the owner: {m['goal']}" + (f"\n\nHis answers / extra info: {extra}" if extra else "")
    plan = ask_planner(prompt, m["id"])
    m = load(m["id"])
    m.update(title=plan.get("title", "")[:40], summary=plan.get("summary", ""), cost=plan.get("cost", ""),
             questions=plan.get("questions") or [], decisions=plan.get("decisions") or [],
             steps=ensure_verify(clean_steps(plan.get("steps") or [])),
             spent=round(m.get("spent", 0) + plan.get("_cost", 0), 3))
    if not m["steps"]:
        m["status"] = "needs-you"; save(m)
        notify(f"🧠 {m['title'] or 'Mission'}: questions", " ".join(m["questions"])[:300] or m["summary"])
        return m
    m["status"] = "running" if m.get("auto_go") else "awaiting-go"
    save(m); log(m["id"], f"PLAN ready: {len(m['steps'])} steps")
    if m["status"] == "awaiting-go":
        dec = "; ".join(f"{d.get('q', '').rstrip('?')}: {d.get('pick', '')}" for d in m["decisions"][:4])
        notify(f"🧠 Plan ready: {m['title']}", f"{m['summary']} {len(m['steps'])} steps." +
               (f" I decided: {dec}. Change any, or say go." if dec else " Say go when ready."))
    return m


def job_meta(jid):
    try:
        j = json.loads((JOBS / jid / "meta.json").read_text())
    except Exception:
        return None
    if j.get("status") == "running" and j.get("pid") and not alive(j["pid"]):
        j["status"], j["progress"] = "failed", "the job's runner stopped unexpectedly"    # don't wait forever on a dead job
    return j


def verify_failed(s):
    """A Verify step (ours or the planner's own) passes ONLY if its report starts with the word PASS
    (markdown, quotes and a leading "Result:" are ignored) and says FAIL nowhere. Anything else — FAIL, a mixed
    report ("PASS on desktop but mobile FAILS"), or prose like "it does not work" — is a failed step."""
    if not (s.get("verify") or s["id"] == "verify" or re.search(r"\bverif", s.get("title", ""), re.I)):
        return False
    text = re.sub(r"^[\s>*_#`'\"\-:]*(?:(?:result|verdict|status)\s*[:\-]\s*[*_`]*)?", "", s.get("summary") or "", flags=re.I)
    return not re.match(r"PASS(ED)?\b", text) or bool(re.search(r"\bFAIL(S|ED|ING|URE)?\b", text))   # "PASS but X FAILS" fails


def start_step(m, s):
    done = [x for x in m["steps"] if x["status"] == "done"]
    ctx = "\n".join(f"- {x['title']}: {x['summary'][:700]}" for x in done) or "- (none yet)"
    task = (f"This is one step of a bigger mission Jarvis is running for the owner.\nMISSION GOAL: {m['goal']}\n"
            f"YOUR STEP: {s['title']}\n{s['task']}\n\nResults of earlier steps:\n{ctx}\n\n"
            "Do only your step. Before you finish, prove it works (tests/build/typecheck, or serve web pages on 127.0.0.1 and "
            "check them with jarvis-browser) and fix what fails. If you hit a blocker, say exactly what's missing in your final message.")
    Path(s["dir"]).mkdir(parents=True, exist_ok=True) if s["dir"].startswith(str(HOME / "Claude Projects")) else None
    if not Path(s["dir"]).is_dir() or os.path.realpath(s["dir"]) == os.path.realpath(HOME):
        if s["worker"] == "hands" or os.path.realpath(s["dir"]) == os.path.realpath(HOME):
            s["dir"] = str(HOME / "Claude Projects" / (re.sub(r"[^a-z0-9]+", "-", (m.get("title") or "mission").lower()).strip("-") or "mission"))
            Path(s["dir"]).mkdir(parents=True, exist_ok=True)        # never the home folder: a project folder of its own
        else:
            s["status"], s["summary"] = "failed", f"the folder {s['dir']} does not exist (the plan must name a real folder or one under ~/Claude Projects)"
            return
    p = subprocess.run([JOB, "start", "--name", f"{m['title'] or 'mission'}: {s['title']}"[:60], "--dir", s["dir"],
                        "--worker", s["worker"], "--model", s["model"], "--quiet", "1", task], capture_output=True, text=True)
    mm = re.search(r"started job (\S+)", p.stdout)
    if not mm:
        s["status"], s["summary"] = "failed", (p.stdout + p.stderr).strip()[-300:]
        return
    s["job"], s["status"] = mm.group(1), "running"
    log(m["id"], f"STEP {s['id']} → {s['worker']} job {s['job']}")


def stop_jobs(m):
    """Stop the jobs of steps that are still running (before their steps are replaced or the mission stops)."""
    for s in m["steps"]:
        if s["status"] == "running" and s.get("job"):
            subprocess.run([JOB, "stop", s["job"]], capture_output=True)
            log(m["id"], f"stopped job {s['job']} of step {s['id']}")


def replan(m, why):
    n = load(m["id"]).get("replans", 0) + 1                  # the counter lives on disk, not in this copy
    if n > MAX_REPLANS:
        log(m["id"], f"re-plan limit reached ({MAX_REPLANS})")
        return False
    update(m["id"], replans=n)
    m["replans"] = n
    log(m["id"], f"REPLAN #{m['replans']}: {why[:200]}")
    state = "\n".join(f"- {s['id']} {s['title']} [{s['worker']}] {s['status']}: {s['summary'][:400]}" for s in m["steps"])
    plan = ask_planner(f"GOAL: {m['goal']}\n\nCURRENT PLAN & RESULTS:\n{state}\n\nWHAT CHANGED: {why}\n\n{REPLAN_PROMPT}", m["id"])
    with locked(m["id"]):
        m = load(m["id"])
        m["spent"] = round(m.get("spent", 0) + plan.get("_cost", 0), 3)
        kept = [s for s in m["steps"] if s["status"] == "done"]
        new = ensure_verify(clean_steps(plan.get("steps") or [], [s["id"] for s in kept]))
        if not new:
            m["summary"] = plan.get("summary", m["summary"]); save(m)
            return False
        stop_jobs(m)                                         # steps being replaced must not keep running untracked
        m["steps"] = kept + new
        save(m)
    return True


def final_report(m):
    res = "\n".join(f"- {s['title']}: {s['summary'][:500]}" for s in m["steps"])
    p = subprocess.run([CLAUDE, "-p", f"Mission goal: {m['goal']}\nStep results:\n{res}\n\nWrite 2-3 plain spoken sentences "
                        "for the owner: what's done, where it is, and what he should check or do next. No markdown.",
                        "--model", "sonnet", "--system-prompt", "You are Jarvis, a concise voice assistant.", "--tools", "",
                        "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence"],
                       capture_output=True, text=True, timeout=180)
    return p.stdout.strip() or "Mission finished. Check each step's results."


def runner(mid, mode):
    update(mid, pid=os.getpid())
    try:
        if mode in ("plan", "answer"):
            m = load(mid)
            m = phase_plan(m, m.get("answers", "") if mode == "answer" else "")
            if m["status"] != "running":
                return
        warned = set()
        while True:
            notes, bad, finished, stuck = [], None, None, None
            with locked(mid):                                # short critical section: read, follow, schedule, write
                m = load(mid)
                if m["status"] in ("stopped", "done", "failed"):
                    return
                # follow running steps
                for s in m["steps"]:
                    if s["status"] != "running":
                        continue
                    j = job_meta(s["job"]) or {"status": "failed", "progress": "the job's files are gone"}
                    js = j.get("status")
                    if js == "done":
                        s["status"], s["summary"] = "done", (j.get("summary") or "")[-1500:]
                        if verify_failed(s):
                            s["status"] = "failed"                  # verification failed -> re-plan the fix
                        log(mid, f"STEP {s['id']} {s['status']}")
                    elif js == "needs-you":
                        if s["id"] not in warned:
                            warned.add(s["id"])
                            notes.append((f"🟡 {m['title']}: needs your OK", f"Step {s['title']}: {j.get('needs', '')[:200]}"))
                    elif js in ("failed", "stopped"):
                        s["status"], s["summary"] = "failed", (j.get("summary") or j.get("progress") or "")[-800:]
                        log(mid, f"STEP {s['id']} {js}")
                    else:
                        warned.discard(s["id"])
                steps = m["steps"]
                failed = [s for s in steps if s["status"] == "failed"]
                if failed:
                    bad = failed[0]
                elif all(s["status"] == "done" for s in steps):
                    finished = True
                else:
                    done_ids = {s["id"] for s in steps if s["status"] == "done"}
                    running = [s for s in steps if s["status"] == "running"]
                    waiting_you = [s for s in steps if s["status"] == "you"]
                    for s in steps:
                        if s["status"] != "pending" or not set(s["after"]) <= done_ids:
                            continue
                        if s["worker"] == "you":
                            s["status"] = "you"
                            notes.append((f"🙋 {m['title']}: your turn", f"{s['title']}: {s['task'][:220]}. Tell me when it's done."))
                            waiting_you.append(s); continue
                        if len(running) >= MAX_PAR:
                            break
                        if any(r["dir"] == s["dir"] for r in running) or (s["worker"] == "hands" and any(r["worker"] == "hands" for r in running)):
                            continue
                        start_step(m, s)
                        if s["status"] == "running":
                            running.append(s)
                    if not running and not waiting_you and not any(s["status"] == "failed" for s in steps):
                        stuck = [s["id"] for s in steps if s["status"] == "pending"]     # nothing can ever start
                    needs = waiting_you or [s for s in running if (job_meta(s["job"]) or {}).get("status") == "needs-you"]
                    m["status"] = "needs-you" if needs and not [s for s in running if (job_meta(s["job"]) or {}).get("status") == "running"] else "running"
                save(m)
            for title, body in notes:
                notify(title, body)
            if stuck:
                update(mid, status="failed", note=f"steps {stuck} wait on each other or on steps that don't exist")
                log(mid, f"STUCK: {stuck}")
                notify(f"⚠️ {m['title']} stopped", "The plan's remaining steps can never start (they wait on each other). Ask me to plan it again.")
                return
            if bad:                                          # a failed step -> re-plan the rest (limited)
                ok = replan(m, f"Step '{bad['title']}' failed: {bad['summary']}")
                if not ok:
                    with locked(mid):
                        m = load(mid); stop_jobs(m); m["status"] = "failed"; save(m)
                    notify(f"⚠️ {m['title']} stopped", f"Step {bad['title']} failed and I couldn't find another way. {m.get('summary', '')[:150]}")
                    return
                continue
            if finished:
                report = final_report(m)
                update(mid, report=report, status="done")
                log(mid, "DONE"); notify(f"✅ {m['title']} — mission done", report[:400])
                return
            time.sleep(4)
    except Exception as e:
        update(mid, status="failed", note=str(e)[:300])
        log(mid, f"CRASH {e}")
        notify("⚠️ Mission error", str(e)[:200])


def spawn(mid, mode):
    cmd = [sys.executable, os.path.abspath(__file__), "_run", mid, mode]
    if shutil.which("systemd-run") and not os.environ.get("JARVIS_NO_SCOPE") and os.environ.get("XDG_RUNTIME_DIR"):
        cmd = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--"] + cmd     # survives the service that started it
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=open(mdir(mid) / "runner.err", "a"), start_new_session=True)
    update(mid, pid=p.pid)


# ---------------- commands ----------------
def in_job():
    return bool(os.environ.get("JARVIS_SANDBOX") or os.environ.get("JARVIS_WORK_DIR"))


def kill_runner(m):
    if alive(m.get("pid")):
        try: os.killpg(m["pid"], signal.SIGTERM)
        except OSError: pass
        for _ in range(20):
            if not alive(m.get("pid")): break
            time.sleep(0.1)


def cmd_start(a):
    go = "--go" in a
    goal = " ".join(x for x in a if x != "--go").strip()
    if not goal:
        sys.exit('usage: jarvis-plan start [--go] "goal"')
    mid = f"{datetime.now():%m%d-%H%M%S}-" + (re.sub(r"[^a-z0-9]+", "-", goal.lower()).strip("-")[:24] or "mission")
    mdir(mid).mkdir(parents=True)
    save({"id": mid, "goal": goal, "status": "planning", "created": now_iso(), "steps": [], "auto_go": go, "spent": 0})
    log(mid, f"START: {goal}")
    spawn(mid, "plan")
    print(f"planning mission {mid} with {PLANNER} — I'll tell you when the plan is ready (~1 min)")


def cmd_go(a):
    m = find(a[0])
    if m["status"] != "awaiting-go":
        sys.exit(f"mission is {m['status']}, not waiting for go")
    update(m["id"], status="running"); log(m["id"], "GO")
    spawn(m["id"], "run")
    print(f"running {m['title']}: {len(m['steps'])} steps")


def cmd_answer(a):
    m = find(a[0])
    kill_runner(m)                                   # never two runners on one mission
    with locked(m["id"]):
        m = load(m["id"]); stop_jobs(m)
        m["answers"] = (m.get("answers", "") + " " + " ".join(a[1:])).strip(); save(m)
    spawn(m["id"], "answer"); print("re-planning with your answer")


def cmd_resume(a):
    m = find(a[0])
    if alive(m.get("pid")):
        sys.exit("this mission's runner is already alive")
    if not m.get("steps") or m["status"] in ("done", "stopped", "awaiting-go"):
        sys.exit(f"mission is {m['status']} — nothing to resume")
    update(m["id"], status="running", resumes=0); log(m["id"], "RESUME by the owner")
    spawn(m["id"], "run"); print(f"resumed {m.get('title') or m['id']}")


def cmd_done(a):
    mid = find(a[0])["id"]; q = a[1].lower() if len(a) > 1 else ""
    with locked(mid):
        m = load(mid)
        hit = [s for s in m["steps"] if s["status"] == "you" and (not q or q in s["id"].lower() or q in s["title"].lower())]
        if not hit:
            sys.exit("no step is waiting for you")
        hit[0]["status"], hit[0]["summary"] = "done", "The owner did it. " + " ".join(a[2:])
        m["status"] = "running"; save(m)
    log(mid, f"YOU-STEP {hit[0]['id']} done")
    if not alive(m.get("pid")):
        spawn(mid, "run")
    print(f"marked '{hit[0]['title']}' done — continuing")


def cmd_list(a):
    ms = [m for m in missions() if "--all" in a or m["status"] not in ("done", "failed", "stopped")
          or (datetime.now() - datetime.fromisoformat(m["updated"])).total_seconds() < 6 * 3600][:6]
    if "--json" in a:
        print(json.dumps([{k: m.get(k) for k in ("id", "title", "goal", "status", "summary")} |
                          {"done": sum(s["status"] == "done" for s in m["steps"]), "total": len(m["steps"])} for m in ms])); return
    for m in ms:
        n = sum(s["status"] == "done" for s in m["steps"])
        cur = ", ".join(s["title"] for s in m["steps"] if s["status"] in ("running", "you"))
        print(f"[{m['status']}] {m.get('title') or m['goal'][:40]} — {n}/{len(m['steps'])} steps" + (f" · now: {cur}" if cur else "")
              + (f" · ${m.get('spent', 0):.2f} planning" if m.get("spent") else "") + f"  id={m['id']}")
    if not ms:
        print("no missions")


def cmd_stop(a):
    m = find(a[0])
    kill_runner(m)
    with locked(m["id"]):
        m = load(m["id"]); stop_jobs(m)
        for s in m["steps"]:
            if s["status"] == "running":
                s["status"] = "stopped"
        m["status"] = "stopped"; save(m)
    log(m["id"], "STOPPED by the owner")
    print(f"stopped mission {m.get('title') or m['id']}")


def main():
    a = sys.argv[1:]
    if not a or a[0] in ("-h", "--help"):
        print(__doc__); sys.exit(0 if a else 1)
    cmd, rest = a[0], a[1:]
    if cmd == "_run":
        return runner(rest[0], rest[1])
    ROOT.mkdir(parents=True, exist_ok=True)
    simple = {"show": lambda r: print(plan_text(find(r[0]))), "status": lambda r: print(plan_text(find(r[0])) + "\n\nlog:\n" +
              "\n".join((mdir(find(r[0])["id"]) / "events.log").read_text().splitlines()[-8:]))}
    if in_job() and cmd not in ("list", "show", "status"):
        sys.exit("refused: a job can't control missions")
    fn = {"start": cmd_start, "go": cmd_go, "answer": cmd_answer, "done": cmd_done, "list": cmd_list, "stop": cmd_stop,
          "resume": cmd_resume, **simple}.get(cmd)
    if not fn or (cmd not in ("start", "list") and not rest):
        print(__doc__); sys.exit(1)
    fn(rest)


if __name__ == "__main__":
    main()
