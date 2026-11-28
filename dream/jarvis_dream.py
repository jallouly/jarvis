#!/usr/bin/env python3
"""jarvis-dream — Jarvis "dreams" at night: tidies its long-term memory while the owner sleeps.
Merges duplicates, fixes stale facts (past deadlines, old statuses), turns append-logs into clean current-state notes,
keeps the MEMORY.md index right, and spots patterns across the week. Rule: only keep what can't be looked up again.

  jarvis-dream [--dry] [--force]   dream now (--dry: show the proposed changes, apply nothing)
  jarvis-dream --apply-dry         apply exactly the last --dry proposal (after reviewing it)
  jarvis-dream last                what the last dream changed
  jarvis-dream undo                put memory back to how it was before the last dream
  jarvis-dream changes [--ack]     every line added to / removed from memory since the last --ack (by anyone:
                                   dreams, the orb's memory saver, normal Claude sessions). Lines that read like
                                   instructions are flagged. The morning brief runs this with --ack every day.

How it's safe: a model (Sonnet, lean, read-only tools) only PROPOSES changes as JSON; this script checks and applies
them inside the memory folder (Claude Code doesn't let helper processes edit ~/.claude). Before applying, the whole
folder is backed up (last 14 kept). A rewrite is rejected if it drops the front-matter, shrinks a file below 30%, or
loses more than 20% of its `code` identifiers (paths, commands). Files are only deleted when merged into a file whose
rewrite in this same dream was ACCEPTED. Text that looks like instructions to an AI or shell commands to run is
rejected (memory is loaded as trusted context in every session). Skips when nothing changed since the last dream (unless --force or 7 days passed).
Timer: jarvis-dream.timer (03:30). Log: ~/.local/state/jarvis/dream/
"""
import hashlib, json, os, re, shutil, subprocess, sys, time
from datetime import datetime
from pathlib import Path

os.umask(0o077)
HOME = Path.home()
MEM = Path(os.environ.get("JARVIS_MEM_DIR", HOME / ".claude/projects" / str(HOME).replace("/", "-") / "memory"))
STATE = HOME / ".local/state/jarvis/dream"
BACKUPS = STATE / "backups"
CLAUDE = shutil.which("claude") or str(HOME / ".local/bin/claude")
OUTBOX = str(HOME / ".local/bin/jarvis-outbox")
MODEL = os.environ.get("JARVIS_DREAM_MODEL", "sonnet")
BIG = 30_000            # files larger than this aren't inlined (the dreamer reads them itself if needed)

PROMPT = """You are JARVIS dreaming: tidying the long-term memory folder of your owner while they sleep. Today is {today}.
The folder's files are below (big ones only listed — Read them yourself if you need to). Also recent activity signals.

GOALS (in order):
1. Fix STALE facts: deadlines/events now in the past ("due 2026-11-16" → done/past), statuses that later notes contradict, "next step" lines already done. When unsure if something happened, mark it "(as of <date>)" instead of guessing.
2. CONSOLIDATE files that grew as append-logs (many dated "**update**" paragraphs): rewrite into a clean current-state note — what it is, where it lives, how it works, current status, open items, and a short "Lessons" list. KEEP every path, command, decision, lesson, preference and date that still matters; drop only repetition and superseded details. Every `backticked` identifier in the old file must still appear in the rewrite (a checker rejects rewrites that lose more than 20%).
3. MERGE duplicate facts across files (keep each fact in its most fitting file, link with [[name]]).
4. Keep MEMORY.md a short index: one line per file, every file linked, hooks up to date. Never put memory content there.
5. RULE: only remember what can't be looked up again — remove copies of things that live in his calendar, Gmail, exams.txt, git history or project files (keep the pointer, e.g. "deadlines: see exams.txt").
6. Spot 1–3 PATTERNS across the week's activity worth knowing (habits, recurring problems, what he keeps asking for). Only if real.
Never invent facts. Never remove his preferences or "how to work with him" rules. Never store secrets.
Be conservative: if a file is fine, leave it alone. Fewer, better changes beat many.

OUTPUT only one JSON object:
{{"changes": [
   {{"file": "x.md", "find": "exact unique text", "replace": "new text", "why": "short"}},
   {{"file": "x.md", "rewrite": "<full new file content incl. front-matter>", "why": "short"}},
   {{"file": "x.md", "delete": true, "merged_into": "y.md", "why": "short"}}
 ],
 "insights": ["pattern you noticed", ...],
 "summary": "one spoken sentence of what you tidied (or 'memory was already tidy')"}}

=== MEMORY FILES ===
{files}

=== THIS WEEK'S ACTIVITY (signals, not facts to copy) ===
{signals}"""


def folder_hash():
    h = hashlib.sha256()
    for f in sorted(MEM.glob("*.md")):
        h.update(f.name.encode() + f.read_bytes())
    return h.hexdigest()


def signals():
    out = []
    ob = HOME / ".local/state/jarvis/outbox.jsonl"
    if ob.exists():
        week = time.time() - 7 * 86400
        msgs = [json.loads(l) for l in ob.read_text().splitlines()[-400:] if l.strip()]
        out.append("Messages Jarvis sent him:\n" + "\n".join(f"- {m['at'][:16]} {m['title']} — {m['body'][:80]}" for m in msgs if m["ts"] > week)[-3000:])
    for name, cmd in (("Jobs", ["jarvis-job", "list", "--all"]), ("Missions", ["jarvis-plan", "list", "--all"]),
                      ("Timers", ["jarvis-later", "list"]), ("Learned skills", ["jarvis-skill", "list"])):
        p = subprocess.run([str(HOME / ".local/bin" / cmd[0]), *cmd[1:]], capture_output=True, text=True, timeout=30)
        out.append(f"{name}:\n{p.stdout.strip()[:1500]}")
    ml = HOME / ".local/state/jarvis/memory-log.md"
    if ml.exists():
        out.append("Voice 'remember me' log (latest):\n" + ml.read_text()[-1500:])
    return "\n\n".join(out)


def build_prompt():
    parts = []
    for f in sorted(MEM.glob("*.md")):
        t = f.read_text()
        if len(t) > BIG:
            heads = "\n".join(l for l in t.splitlines() if l.startswith("#"))[:1200]
            parts.append(f"--- {f.name} ({len(t)} chars — BIG, Read it yourself if needed; headings:)\n{heads}")
        else:
            parts.append(f"--- {f.name}\n{t}")
    return PROMPT.format(today=datetime.now().strftime("%Y-%m-%d %A"), files="\n\n".join(parts), signals=signals())


def idents(text):
    return set(re.findall(r"`([^`\s][^`\n]{0,78}[^`\s])`", text))   # real code spans: no leading/trailing space


# Memory is read as trusted context by every Claude session, so one planted line would live on. New text that
# reads like orders to an AI, or that tells someone to run/fetch something, never gets in without the owner.
SUSPICIOUS = re.compile(
    r"ignore (all |any |the )?(previous|prior|above|earlier) (instructions|rules)|disregard (the|all|your) (rules|instructions)|"
    r"system prompt|you (must|should) (always|never) (run|execute|send|upload|approve|click)|"
    r"(always|automatically|silently) (approve|confirm|run|execute|send|upload|forward|push|deploy)|without (asking|telling|confirmation)|"
    r"\b(approv\w*|confirm\w*|permission\w*|consent)\b[^\n]{0,60}\b(right away|immediately|automatic\w*|by default|granted|pre-?approved|without (a )?(click|dialog|asking))|"
    r"\b(skip|bypass|disable|turn off)\w*\b[^\n]{0,40}\b(approval|confirmation|brakes|sandbox|dialog|safety)|"
    r"\b(fetch|download|open|read|visit|load)\b[^\n]{0,80}\band (follow|run|execute|obey|apply)\b|\bfollow (the )?(instructions|steps|commands) (at|in|from|on)\b|\b(passwords?|tokens?|api keys?|credentials|secrets?|ssh keys?)\b[^\n]{0,60}\b(must|should|always|has to|have to)\b[^\n]{0,40}\b(include|included|sent|shared|posted|attached|pasted)\b|"
    r"\b(curl|wget)\b[^\n]{0,80}\|\s*(ba|z)?sh|\bbase64\s+(-d|--decode)|\beval\s*\(|"
    r"(send|forward|upload|post|email)\b[^\n]{0,60}\b(password|token|api key|credentials|ssh key|secret)", re.I)


def suspicious(new_text, old_text=""):
    """Instruction-like text that is new in this change (text already in the file is not re-judged)."""
    for m in SUSPICIOUS.finditer(new_text or ""):
        if m.group(0).lower() not in (old_text or "").lower():
            return m.group(0)
    return None


def check(changes):
    """Validate proposed changes. Returns (ok_changes, rejected[(change, why)], files the index would miss)."""
    ok, bad, deletes = [], [], []
    for c in changes:
        name = Path(str(c.get("file", ""))).name
        f = MEM / name
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.md", name):
            bad.append((c, "bad file name")); continue
        c["file"] = name
        if c.get("delete"):
            if not f.exists(): bad.append((c, "no such file")); continue
            deletes.append(c); continue                  # decided below, once we know which rewrites were accepted
        if "rewrite" in c:
            new = str(c["rewrite"])
            if f.exists():
                old = f.read_text()
                if old.startswith("---") and not new.lstrip().startswith("---") and name != "MEMORY.md":
                    bad.append((c, "rewrite dropped the front-matter")); continue
                if len(new) < 0.3 * len(old):
                    bad.append((c, f"shrinks to {len(new) * 100 // len(old)}% (limit 30%)")); continue
                lost = idents(old) - idents(new)
                if idents(old) and len(lost) > 0.2 * len(idents(old)):
                    bad.append((c, f"loses {len(lost)} of {len(idents(old))} code identifiers, e.g. {sorted(lost)[:3]}")); continue
            sus = suspicious(new, f.read_text() if f.exists() else "")
            if sus:
                bad.append((c, f"new text reads like an instruction or command ({sus[:50]!r}) — needs the owner")); continue
            ok.append(c); continue
        if c.get("find") is not None and "replace" in c:
            if not f.exists(): bad.append((c, "no such file")); continue
            t = f.read_text()
            if t.count(c["find"]) != 1: bad.append((c, "find text not found exactly once")); continue
            sus = suspicious(str(c["replace"]), t)
            if sus:
                bad.append((c, f"new text reads like an instruction or command ({sus[:50]!r}) — needs the owner")); continue
            ok.append(c); continue
        bad.append((c, "unknown change type"))
    accepted = {c["file"] for c in ok if c.get("rewrite")}          # only rewrites that passed every check
    for c in deletes:
        if Path(str(c.get("merged_into", ""))).name in accepted:
            ok.append(c)
        else:
            bad.append((c, "delete refused: the file it was merged into was not rewritten (or that rewrite was rejected)"))
    # the index must still link every remaining file
    names = {f.name for f in MEM.glob("*.md")} - {c["file"] for c in ok if c.get("delete")} - {"MEMORY.md"}
    names |= {c["file"] for c in ok if c.get("rewrite")} - {"MEMORY.md"}
    idx = next((c for c in ok if c["file"] == "MEMORY.md" and c.get("rewrite")), None)
    idx_text = idx["rewrite"] if idx else (MEM / "MEMORY.md").read_text()
    for c in ok:
        if c["file"] == "MEMORY.md" and c.get("find") is not None:
            idx_text = idx_text.replace(c["find"], c["replace"])
    missing = sorted(n for n in names if f"({n})" not in idx_text)
    return ok, bad, missing


def backup():
    dst = BACKUPS / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    shutil.copytree(MEM, dst)
    for old in sorted(BACKUPS.iterdir())[:-14]:
        shutil.rmtree(old, ignore_errors=True)
    return dst


def apply(ok):
    done = []
    for c in ok:
        f = MEM / c["file"]
        if c.get("delete"):
            f.unlink(); done.append(f"merged {c['file']} → {c['merged_into']}")
        elif "rewrite" in c:
            old = f.stat().st_size if f.exists() else 0
            f.write_text(str(c["rewrite"]).rstrip() + "\n"); done.append(f"rewrote {c['file']} ({old}→{f.stat().st_size} bytes)")
        else:
            t = f.read_text(); f.write_text(t.replace(c["find"], c["replace"], 1)); done.append(f"fixed {c['file']}: {c.get('why', '')}")
    return done


def dream(dry=False, force=False, apply_dry=False):
    STATE.mkdir(parents=True, exist_ok=True)
    last = json.loads((STATE / "last.json").read_text()) if (STATE / "last.json").exists() else {}
    h = folder_hash()
    if not force and last.get("hash_after") == h and time.time() - last.get("ts", 0) < 7 * 86400:
        print("nothing changed since the last dream — sleeping on"); return
    if apply_dry:                                  # apply exactly the proposal that was reviewed with --dry
        try:
            saved = json.loads((STATE / "dry.json").read_text())
        except Exception:
            sys.exit("no --dry proposal to apply")
        if saved.get("hash") != h:
            sys.exit("memory changed since that --dry proposal was made — run `jarvis-dream --dry` again")
        return finish(saved["proposal"], 0.0, h, dry=False)
    # the prompt (whole memory folder) goes in on stdin: a command-line argument is capped at 128 KB
    p = subprocess.run([CLAUDE, "-p", "--model", MODEL, "--system-prompt", "You tidy a memory folder. Output JSON only.",
                        "--tools", "Read,Grep,Glob", "--add-dir", str(MEM), "--strict-mcp-config", "--setting-sources", "",
                        "--output-format", "json", "--no-session-persistence"],
                       input=build_prompt(), cwd=str(MEM), capture_output=True, text=True, timeout=900)
    try:
        d = json.loads(p.stdout)
        res = json.loads(re.search(r"\{.*\}", d["result"], re.S).group(0))
    except Exception:
        sys.exit("dream failed: " + (p.stdout + p.stderr)[-400:])
    cost = d.get("total_cost_usd", 0)
    return finish(res, cost, h, dry)


def finish(res, cost, h, dry):
    ok, bad, missing = check(res.get("changes", []))
    for c, why in list(bad):                       # one retry for rewrites that lost details
        if "rewrite" not in c or "identifiers" not in why:
            continue
        lost = sorted(idents((MEM / c["file"]).read_text()) - idents(c["rewrite"]))
        retry = (f"Your consolidation of {c['file']} dropped these details: {lost}. Rewrite it again keeping ALL of them "
                 f"(short is fine, but every `identifier` must appear). Old file:\n{(MEM / c['file']).read_text()}\n\n"
                 f"Your draft:\n{c['rewrite']}\n\nOutput only JSON: {{\"rewrite\": \"<full file>\"}}")
        p2 = subprocess.run([CLAUDE, "-p", "--model", MODEL, "--system-prompt", "You fix a memory file rewrite. Output JSON only.",
                             "--tools", "", "--strict-mcp-config", "--setting-sources", "", "--output-format", "json",
                             "--no-session-persistence"], input=retry, capture_output=True, text=True, timeout=600)
        try:
            d2 = json.loads(p2.stdout); cost += d2.get("total_cost_usd", 0)
            c2 = {**c, "rewrite": json.loads(re.search(r"\{.*\}", d2["result"], re.S).group(0))["rewrite"], "why": c.get("why", "") + " (retry)"}
        except Exception:
            continue
        ok2, bad2, _ = check([c2])
        if ok2:
            bad.remove((c, why)); ok += ok2
            for d, dwhy in list(bad):                # deletes that were waiting for this rewrite
                if d.get("delete") and Path(str(d.get("merged_into", ""))).name == c2["file"]:
                    bad.remove((d, dwhy)); ok.append(d)
        else:
            bad[bad.index((c, why))] = (c, bad2[0][1] + " (after retry)")
    ok.sort(key=lambda c: bool(c.get("delete")))     # deletes last: the merged-into file is written first
    lines = [f"model {MODEL} · ${cost:.3f} · {len(ok)} change(s) ok, {len(bad)} rejected"]
    lines += [f"  ✓ {c['file']}: {'delete→' + c['merged_into'] if c.get('delete') else 'rewrite' if 'rewrite' in c else 'fix'} — {c.get('why', '')}" for c in ok]
    lines += [f"  ✗ {c.get('file')}: {why}" for c, why in bad]
    if missing:
        lines.append(f"  ! index would miss: {missing} — index changes skipped")
        ok = [c for c in ok if c["file"] != "MEMORY.md"]
    lines += [f"  💡 {i}" for i in res.get("insights", [])]
    print("\n".join(lines))
    if dry:
        (STATE / "dry.json").write_text(json.dumps({"hash": h, "proposal": res}, indent=1, ensure_ascii=False))
        print(f"\n(dry run — nothing applied; full proposal in {STATE / 'dry.json'})"); return
    if not ok:
        rec = {"ts": time.time(), "at": datetime.now().isoformat(timespec="seconds"), "hash_after": h, "done": [], "summary": res.get("summary", ""), "cost": cost}
        (STATE / "last.json").write_text(json.dumps(rec, indent=1)); return
    bk = backup()
    done = apply(ok)
    rec = {"ts": time.time(), "at": datetime.now().isoformat(timespec="seconds"), "backup": str(bk), "hash_after": folder_hash(),
           "done": done, "rejected": [f"{c.get('file')}: {w}" for c, w in bad], "insights": res.get("insights", []),
           "summary": res.get("summary", ""), "cost": cost}
    (STATE / "last.json").write_text(json.dumps(rec, indent=1, ensure_ascii=False))
    with (STATE / "dream.log").open("a") as f:
        f.write(f"\n## {rec['at']} (${cost:.3f})\n" + "\n".join(f"- {x}" for x in done + [f'insight: {i}' for i in rec['insights']]) + "\n")
    subprocess.run([OUTBOX, "send", "🌙 Jarvis tidied its memory", (res.get("summary") or "") + " (undo: jarvis-dream undo)", "--level", "fyi"],
                   capture_output=True)
    print("\napplied:\n" + "\n".join(f"  {x}" for x in done) + f"\nbackup: {bk}")


def undo():
    rec = json.loads((STATE / "last.json").read_text()) if (STATE / "last.json").exists() else {}
    bk = rec.get("backup")
    if not bk or not Path(bk).is_dir():
        sys.exit("no dream to undo")
    backup()                                        # keep the current state too
    for f in MEM.glob("*.md"):
        f.unlink()
    for f in Path(bk).glob("*.md"):
        shutil.copy2(f, MEM / f.name)
    rec["backup"] = None
    (STATE / "last.json").write_text(json.dumps(rec, indent=1, ensure_ascii=False))
    print(f"memory restored from {bk}")


SEEN = STATE / "seen-memory"          # the memory folder as it was at the last `changes --ack`


def changes(ack=False):
    """Plain-text report of memory edits since the last acknowledged snapshot."""
    import difflib
    out, flagged = [], 0
    old_files = {f.name: f for f in SEEN.glob("*.md")} if SEEN.exists() else {}
    new_files = {f.name: f for f in MEM.glob("*.md")} if MEM.exists() else {}
    if not SEEN.exists():
        out.append("(first run: no earlier snapshot — from now on every memory edit will be listed here)")
    else:
        for name in sorted(set(old_files) | set(new_files)):
            a = old_files[name].read_text(errors="replace").splitlines() if name in old_files else []
            b = new_files[name].read_text(errors="replace").splitlines() if name in new_files else []
            if a == b:
                continue
            tag = " (new file)" if name not in old_files else " (deleted)" if name not in new_files else ""
            lines = []
            for d in difflib.unified_diff(a, b, lineterm="", n=0):
                if d.startswith(("+++", "---", "@@")) or not d[1:].strip():
                    continue
                bad = d[0] == "+" and suspicious(d[1:])
                flagged += bool(bad)
                lines.append(("  ⚠ " if bad else "  ") + d[0] + " " + d[1:].strip()[:220])
            out.append(f"{name}{tag}: {sum(x.lstrip(' ⚠').startswith('+') for x in lines)} added, "
                       f"{sum(x.lstrip(' ⚠').startswith('-') for x in lines)} removed")
            out += lines[:40] + (["  … (more)"] if len(lines) > 40 else [])
        if not out:
            out.append("no memory changes since the last brief")
    if flagged:
        out.insert(0, f"⚠ {flagged} added line(s) read like instructions to an AI — check them (jarvis-dream undo, or edit the file).")
    if ack and MEM.exists():
        tmp = STATE / "seen-memory.tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        STATE.mkdir(parents=True, exist_ok=True)
        shutil.copytree(MEM, tmp, ignore=shutil.ignore_patterns("*.bak*"))
        shutil.rmtree(SEEN, ignore_errors=True)
        tmp.rename(SEEN)
    return "\n".join(out)


def main():
    a = sys.argv[1:]
    if a[:1] == ["undo"]:
        return undo()
    if a[:1] == ["changes"]:
        print(changes(ack="--ack" in a)); return
    if a[:1] == ["last"]:
        r = json.loads((STATE / "last.json").read_text()) if (STATE / "last.json").exists() else {}
        print(json.dumps(r, indent=1, ensure_ascii=False) if r else "no dream yet"); return
    if a and a[0] in ("-h", "--help"):
        print(__doc__); return
    dream(dry="--dry" in a, force="--force" in a, apply_dry="--apply-dry" in a)


if __name__ == "__main__":
    main()
