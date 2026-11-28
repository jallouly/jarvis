"""Skill tests for Jarvis's learned skills (`jarvis-skill test …`), after Anthropic's skill-creator evals:

1. Replay tests  — run the skill with test args (no AI), check exit 0 + expected output, time it.
                    Skills that need Brave are SKIPPED (not "broken") when Brave isn't open.
2. Trigger evals — one Haiku call (lean, ~$0.002) sees every skill's description plus decoy abilities and
   picks a skill for each test request: "triggers" must pick this skill, "non_triggers" must not.
   A miss means the description needs fixing (or two skills overlap).

Tests: skills/learned/<name>/tests.json  {"runs": [{"args": [...], "expect": "regex"}], "triggers": [...], "non_triggers": [...]}
Last results: skills/learned/<name>/tests-last.json · `--report` sends the result to the outbox
(all fine -> quiet note; something broke -> asks him whether to re-learn it).
"""
import json, re, shutil, subprocess, sys, time
from datetime import datetime
from pathlib import Path

HOME = Path.home()
REPO = Path(__file__).resolve().parent.parent
LEARNED = REPO / "skills/learned"
CLAUDE = shutil.which("claude") or str(HOME / ".local/bin/claude")
SKILL = str(HOME / ".local/bin/jarvis-skill")
OUTBOX = str(HOME / ".local/bin/jarvis-outbox")
DECOYS = {
    "job": "Do real work in a project folder: code, fix bugs, write documents (a Claude Code / Antigravity job).",
    "hands": "Do something on his screen or a website that no learned skill covers (screen-control job).",
    "browser-read": "Read or summarize the Brave page he is looking at right now.",
    "play": "Play music or a video (YouTube, TIDAL).",
    "timer": "Set a reminder or a follow-up for later.",
    "answer": "Just answer a question from knowledge or a quick web search.",
}


def skills(name=None):
    out = []
    for d in sorted(LEARNED.iterdir()) if LEARNED.exists() else []:
        if not d.is_dir() or d.name.startswith("_") or (name and d.name != name):
            continue
        desc = re.search(r"^description: (.+)$", (d / "SKILL.md").read_text(), re.M)
        tests = json.loads((d / "tests.json").read_text()) if (d / "tests.json").exists() else {}
        out.append({"name": d.name, "dir": d, "desc": desc.group(1) if desc else "", "tests": tests,
                    "browser": "jarvis-browser" in (d / "scripts/run.sh").read_text()})
    return out


def brave_up():
    p = subprocess.run([str(HOME / ".local/bin/jarvis-browser"), "status"], capture_output=True, text=True)
    return p.stdout.strip().startswith("connected")


def replay(sk, brave):
    res = []
    for t in sk["tests"].get("runs", []):
        if sk["browser"] and not brave:
            res.append({"args": t["args"], "status": "skipped", "why": "Brave isn't open"}); continue
        t0 = time.time()
        try:
            p = subprocess.run([SKILL, "run", sk["name"], *t["args"]], capture_output=True, text=True, timeout=180)
            out, code = p.stdout + p.stderr, p.returncode
        except subprocess.TimeoutExpired:
            out, code = "timed out after 180 s", 124
        secs = round(time.time() - t0, 1)
        ok = code == 0 and (not t.get("expect") or re.search(t["expect"], out, re.I))
        why = "" if ok else (f"exit {code}" + (" (its own check failed — the site changed?)" if code == 3 else "")
                             if code else f"output didn't match /{t.get('expect')}/")
        res.append({"args": t["args"], "status": "pass" if ok else "FAIL", "secs": secs, "why": why, "tail": out.strip()[-300:]})
    return res


def trigger_eval(sks):
    catalog = {f"jarvis-{s['name']}": s["desc"] for s in sks} | DECOYS
    queries = []
    for s in sks:
        queries += [(q, s["name"], True) for q in s["tests"].get("triggers", [])]
        queries += [(q, s["name"], False) for q in s["tests"].get("non_triggers", [])]
    if not queries:
        return {}, 0.0
    prompt = ("Abilities (name: when to use):\n" + "\n".join(f"- {k}: {v}" for k, v in catalog.items()) +
              "\n\nFor each request, pick the ONE ability Jarvis should use. Reply with only a JSON list of names, same order.\n" +
              "\n".join(f"{i + 1}. {q}" for i, (q, _, _) in enumerate(queries)))
    p = subprocess.run([CLAUDE, "-p", prompt, "--model", "haiku", "--system-prompt", "You route requests to abilities. Output JSON only.",
                        "--tools", "", "--strict-mcp-config", "--setting-sources", "", "--output-format", "json",
                        "--no-session-persistence"], capture_output=True, text=True, timeout=180)
    try:
        d = json.loads(p.stdout)
        picks = json.loads(re.search(r"\[.*\]", d["result"], re.S).group(0))
    except Exception:
        return {"error": "trigger eval failed: " + (p.stdout + p.stderr)[-200:]}, 0.0
    out = {}
    for (q, name, should), pick in zip(queries, picks):
        hit = str(pick).replace("jarvis-", "") == name
        out.setdefault(name, []).append({"q": q, "should": should, "picked": pick, "status": "pass" if hit == should else "FAIL"})
    return out, d.get("total_cost_usd", 0)


def main(a):
    name = next((x for x in a if not x.startswith("--")), None)
    sks = skills(None if name in (None, "--all") else name)
    if not sks:
        print("no learned skills to test" if not name else f"no approved skill '{name}'"); return
    brave = brave_up()
    trig, cost = trigger_eval(skills()) if "--triggers" in a or "--report" in a else ({}, 0.0)
    broken, lines = [], []
    for s in sks:
        if not s["tests"]:
            lines.append(f"{s['name']}: no tests.json yet"); continue
        rp = replay(s, brave)
        tr = trig.get(s["name"], [])
        result = {"at": datetime.now().isoformat(timespec="seconds"), "replay": rp, "triggers": tr}
        (s["dir"] / "tests-last.json").write_text(json.dumps(result, indent=1, ensure_ascii=False))
        rf = [r for r in rp if r["status"] == "FAIL"]
        tf = [t for t in tr if t["status"] == "FAIL"]
        rp_txt = ", ".join(f"{r['status']}" + (f" {r['secs']}s" if r.get("secs") else f" ({r['why']})" if r["status"] == "skipped" else "") for r in rp)
        tr_txt = f" · triggers {sum(t['status'] == 'pass' for t in tr)}/{len(tr)}" if tr else ""
        lines.append(f"{s['name']}: replay {rp_txt or 'none'}{tr_txt}")
        for r in rf:
            lines.append(f"   ✗ run {r['args']}: {r['why']}")
        for t in tf:
            lines.append(f"   ✗ \"{t['q']}\" {'should' if t['should'] else 'should NOT'} use it (picked {t['picked']})")
        if rf or tf:
            broken.append((s["name"], rf, tf))
    if "error" in trig:
        lines.append(trig["error"])
    if cost:
        lines.append(f"(trigger eval cost ${cost:.4f})")
    print("\n".join(lines))
    if "--report" in a:
        if broken:
            n, rf, tf = broken[0]
            why = rf[0]["why"] if rf else f"it triggers wrong for \"{tf[0]['q']}\""
            subprocess.run([OUTBOX, "send", f"🔧 Skill check: {len(broken)} need fixing", f"{n}: {why}. Want me to re-learn it?",
                            "--level", "ask"], capture_output=True)
        else:
            subprocess.run([OUTBOX, "send", "✅ Skill check", f"All {len(sks)} learned skills still work.", "--level", "fyi"],
                           capture_output=True)
    sys.exit(1 if broken else 0)
