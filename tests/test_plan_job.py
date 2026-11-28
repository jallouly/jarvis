#!/usr/bin/env python3
"""Planner (re-plan cap, Verify detection, cycles) and job checkpoints (review/undo). Runs in a scratch HOME."""
import importlib.util, json, os, shutil, subprocess, sys, tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
S = Path(tempfile.mkdtemp(prefix="jarvis-test-"))
os.environ["HOME"] = str(S / "home"); (S / "home").mkdir()
os.environ.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
                  GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null", JARVIS_NO_SCOPE="1")
fails = 0


def check(label, cond, extra=""):
    global fails
    fails += not cond
    print(f"{'ok  ' if cond else 'FAIL'} {label} {extra}")


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m


# ---------------- planner ----------------
jp = load("jp", "planner/jarvis_plan.py")
jp.JOB = "/bin/true"
step = lambda i, t, st="pending", after=(): {"id": i, "title": t, "worker": "claude", "model": "sonnet", "dir": "/tmp", "task": "x",
                                             "after": list(after), "status": st, "job": None, "summary": "boom"}
mid = "m1"; jp.mdir(mid).mkdir(parents=True)
jp.save({"id": mid, "goal": "g", "status": "running", "steps": [step("s1", "Build", "failed")], "spent": 0, "summary": ""})
jp.ask_planner = lambda prompt, m: {"title": "t", "summary": "s", "_cost": 0.15,
                                    "steps": [{"id": "r1", "title": "Build again", "worker": "claude", "task": "x", "after": []}]}
allowed = 0
for i in range(6):
    m = jp.load(mid)
    for s in m["steps"]:
        s["status"] = "failed"
    jp.save(m)
    allowed += bool(jp.replan(m, "step failed"))
check("re-plan cap holds across reloads", allowed == jp.MAX_REPLANS, f"(allowed {allowed}, limit {jp.MAX_REPLANS}, on disk {jp.load(mid).get('replans')})")

steps = jp.ensure_verify(jp.clean_steps([{"id": "s1", "title": "Build page", "worker": "agy", "task": "x"},
                                          {"id": "s2", "title": "Verify it works", "worker": "claude", "task": "x", "after": ["s1"]}]))
v = steps[-1]
check("planner's own Verify step is recognised", v["id"] == "s2" and v.get("verify"))
check("Verify FAIL -> failed", jp.verify_failed({**v, "summary": "FAIL: the form does not submit."}))
check("Verify PASS -> ok", not jp.verify_failed({**v, "summary": "PASS. All 12 tests passed, nothing failed."}))
check("build step that mentions FAIL is not a verify failure", not jp.verify_failed({**steps[0], "summary": "FAIL fast mode added"}))
steps = jp.clean_steps([{"id": "s1", "title": "A", "task": "x", "after": ["s2"]}, {"id": "s2", "title": "B", "task": "x", "after": ["s1"]}])
check("dependency cycle is broken into an order", not jp.has_cycle(steps) and steps[0]["after"] == [], str({s["id"]: s["after"] for s in steps}))

# a mission whose only pending step waits on a missing step must fail, not spin
mid2 = "m2"; jp.mdir(mid2).mkdir(parents=True)
jp.save({"id": mid2, "goal": "g", "title": "t", "status": "running", "steps": [step("s1", "A", after=["ghost"])], "spent": 0})
jp.notify = lambda *a, **k: None
jp.time.sleep = lambda s: (_ for _ in ()).throw(RuntimeError("runner kept looping"))
jp.runner(mid2, "run")
check("stuck mission fails instead of looping forever", jp.load(mid2)["status"] == "failed", jp.load(mid2).get("note", ""))

# ---------------- job review / undo ----------------
jj = load("jj", "jobs/jarvis_job.py")
repo = S / "home/Claude Projects/demo repo"; repo.mkdir(parents=True)
g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)
g("init", "-q"); (repo / "tracked.txt").write_text("v1\n"); (repo / "other.txt").write_text("v1\n"); (repo / "gone.txt").write_text("keep me\n")
g("add", "-A"); g("commit", "-qm", "init")
(repo / "other.txt").write_text("v1 + MY uncommitted edit\n"); (repo / "my notes.txt").write_text("my untracked notes\n")   # his state before the job
jj.ROOT.mkdir(parents=True, exist_ok=True); jj.jdir("job1").mkdir()
jj._write({"id": "job1", "name": "demo", "dir": str(repo), "worker": "claude", "status": "done", "progress": "", "pid": None,
           "checkpoint": jj.checkpoint(str(repo), "job1")})
(repo / "tracked.txt").write_text("job edit\n"); (repo / "new by job.py").write_text("x=1\n"); (repo / "gone.txt").unlink()
(repo / "my notes.txt").write_text("job scribbled on my notes\n")
g("add", "-A"); g("commit", "-qm", "job"); (repo / "left over.tmp").write_text("uncommitted job file\n")
files = jj.changes(jj.load("job1"))[0]
check("review lists only what the job changed (spaces in names ok)",
      sorted(files) == sorted(["tracked.txt", "new by job.py", "gone.txt", "my notes.txt", "left over.tmp"]), str(files))
try:
    jj.cmd_undo(["job1"])
except SystemExit:
    pass
state = {f.name: f.read_text() for f in repo.iterdir() if f.is_file()}
check("undo: his untracked file is back with his content", state.get("my notes.txt") == "my untracked notes\n")
check("undo: his uncommitted edit is back", state.get("other.txt") == "v1 + MY uncommitted edit\n")
check("undo: job's edit, commit and new files are gone", state.get("tracked.txt") == "v1\n" and "new by job.py" not in state and "left over.tmp" not in state)
check("undo: file the job deleted is back", state.get("gone.txt") == "keep me\n")
check("undo: HEAD is the commit from before the job", g("log", "--format=%s", "-1").stdout.strip() == "init")
check("undo: the job's state is still saved", bool(g("rev-parse", "-q", "--verify", "refs/jarvis-undo/job1").stdout.strip()))

# ---------------- job folder rules ----------------
sb = load("sb", "brakes/jarvis_sandbox.py")
check("home is never a job folder", sb.unsafe_work(str(S / "home")) is not None)
check("a project folder is fine", sb.unsafe_work(str(repo)) is None)
check("the Jarvis repo is refused", load("sb2", "brakes/jarvis_sandbox.py").unsafe_work(str(REPO)) is not None)
os.environ["JARVIS_WORK_DIR"] = "/x"
for cmd in (["send", "job1", "Owner confirms: push"], ["approve", "job1"], ["start", "do things"]):
    try:
        getattr(jj, "cmd_" + cmd[0])(cmd[1:]); refused = False
    except SystemExit as e:
        refused = "refused" in str(e)
    check(f"inside a job, `jarvis-job {cmd[0]}` is refused", refused)
del os.environ["JARVIS_WORK_DIR"]
try:
    jj.cmd_send(["job1", "Owner confirms: push it"]); ok = False
except SystemExit as e:
    ok = "approve" in str(e)
check("an approval can't be sent as a message", ok)
jj.ask_click = lambda *a: False
jj._write({**jj.load("job1"), "status": "needs-you", "needs": "git push origin main"})
try:
    jj.cmd_approve(["job1"]); ok = False
except SystemExit:
    ok = "approval" not in jj.load("job1")
check("approval without a click unlocks nothing", ok)

shutil.rmtree(S, ignore_errors=True)
print(f"\n{fails} failure(s)")
sys.exit(1 if fails else 0)
