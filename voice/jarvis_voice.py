#!/usr/bin/env python3
"""jarvis-voice — voice mode for Claude Code: Jarvis reads its replies out loud.

  jarvis-voice on | off | status
  jarvis-voice list                 voices you can pick (* = current)
  jarvis-voice set <name|id>        e.g. "jarvis-voice set george" — Jarvis says hi in the new voice
  jarvis-voice hook       (used by the Claude Code Stop hook; reads hook JSON on stdin)

When ON, every finished Claude reply is spoken (short version, ~70 words) via jarvis-say.
When OFF, the hook exits instantly — zero cost.
"""
import json, os, subprocess, sys, urllib.parse, urllib.request
from pathlib import Path

FLAG = Path.home() / ".config/jarvis/voice-on"
SAY = Path.home() / ".local/bin/jarvis-say"


def last_text(payload):
    msg = payload.get("last_assistant_message")
    if isinstance(msg, str) and msg.strip():
        return msg
    path = payload.get("transcript_path")
    if not path or not os.path.exists(path):
        return ""
    with open(path, "rb") as f:  # read only the tail of the transcript
        f.seek(0, 2); size = f.tell(); f.seek(max(0, size - 400_000))
        lines = f.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except Exception:
            continue
        if e.get("type") == "user" and isinstance(e.get("message", {}).get("content"), str):
            break  # reached the user's prompt: nothing spoken this turn
        if e.get("type") != "assistant":
            continue
        parts = [c.get("text", "") for c in e.get("message", {}).get("content", [])
                 if isinstance(c, dict) and c.get("type") == "text"]
        if any(p.strip() for p in parts):
            return "\n".join(parts)
    return ""


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "on":
        FLAG.parent.mkdir(parents=True, exist_ok=True); FLAG.touch()
        print("voice mode ON — Jarvis will speak replies")
        subprocess.Popen([str(SAY), "Voice mode on."], start_new_session=True)
    elif cmd == "off":
        FLAG.unlink(missing_ok=True)
        subprocess.run([str(SAY), "--stop"])
        print("voice mode OFF")
    elif cmd in ("list", "set"):
        try:
            data = json.load(urllib.request.urlopen("http://127.0.0.1:8765/voices", timeout=5))
        except Exception:
            print("speech service is off (systemctl --user start jarvis-stt)"); sys.exit(1)
        if cmd == "list":
            for v in data["voices"]:
                print(f"{'*' if v['id'] == data['current'] else ' '} {v['label']:<8} {v['note']:<42} {v['id']}")
            return
        q = " ".join(sys.argv[2:]).strip().lower()
        hit = next((v for v in data["voices"] if q in (v["id"].lower(), v["label"].lower())), None) \
            or next((v for v in data["voices"] if q and q in v["id"].lower() + " " + v["label"].lower()), None)
        if not hit:
            print(f"no voice '{q}'. Try: " + ", ".join(v["label"] for v in data["voices"])); sys.exit(1)
        tok = (Path.home() / ".local/state/jarvis/stt-token")
        urllib.request.urlopen("http://127.0.0.1:8765/voice?set=" + urllib.parse.quote(hit["id"]) + "&k="
                               + (tok.read_text().strip() if tok.exists() else ""), timeout=5)
        print(f"voice set to {hit['label']} ({hit['note']})")
    elif cmd == "status":
        print("ON" if FLAG.exists() else "OFF")
    elif cmd == "hook":
        if not FLAG.exists() or os.environ.get("JARVIS_ORB"):  # orb speaks its own replies
            return
        try:
            payload = json.load(sys.stdin)
        except Exception:
            return
        text = last_text(payload)
        if text.strip():
            # speak in the background so Claude isn't blocked
            subprocess.Popen([str(SAY), text], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        print(__doc__); sys.exit(1)


if __name__ == "__main__":
    main()
