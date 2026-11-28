#!/usr/bin/env python3
"""jarvis-say — Jarvis speaks out loud.

  jarvis-say "text"            speak text (or pipe text on stdin)
  jarvis-say --max 40 "text"   cap at ~40 words (default 70, cut at a sentence end)
  jarvis-say --stop            stop whatever Jarvis is saying
  jarvis-say --engine edge|elevenlabs "text"   force an engine
  jarvis-say --out FILE.mp3 [--lang en|fr|ar] "text"   only synthesize to a file (no playback)

Engines (config: ~/.config/jarvis/voice.env, KEY=value lines):
  JARVIS_TTS=edge          free Microsoft neural voices (default, no account)
  JARVIS_TTS=elevenlabs    needs ELEVENLABS_API_KEY (+ optional ELEVENLABS_VOICE_ID)
  JARVIS_VOICE_EN / _FR / _AR   override edge voices
Language is picked per message: Arabic script -> Tunisian Arabic voice,
French-looking text -> French voice, else British English.
Falls back to edge if ElevenLabs fails (no key, quota, offline).
"""
import json, os, re, signal, subprocess, sys, tempfile, urllib.parse, urllib.request
from pathlib import Path

os.umask(0o077)

CONF = Path.home() / ".config/jarvis/voice.env"
STATE = Path.home() / ".local/state/jarvis"
PIDFILE = STATE / "say.pid"
EDGE = os.path.expanduser("~/.local/bin/edge-tts")
VOICES = {"en": "en-GB-RyanNeural", "fr": "fr-FR-HenriNeural", "ar": "ar-TN-HediNeural"}
FR_WORDS = set("le la les des une est et pour avec vous je tu nous dans sur pas que qui merci bonjour très".split())


def load_conf():
    conf = {}
    if CONF.exists():
        for line in CONF.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip().strip('"').strip("'")
    conf.update({k: v for k, v in os.environ.items() if k.startswith(("JARVIS_", "ELEVENLABS_"))})
    return conf


def clean(text, max_words):
    t = re.sub(r"```.*?```", " ", text, flags=re.S)           # code blocks
    t = re.sub(r"`([^`]*)`", r"\1", t)                         # inline code -> plain
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)             # [label](link) -> label
    t = re.sub(r"https?://\S+", "", t)                         # bare URLs
    # file paths: say the last part ("~/University/sem7" -> "the sem7 folder"); dates like 17/11/2026 are not paths
    def _path(m):
        p = m.group(0).rstrip(".,;:")
        tail = m.group(0)[len(p):]
        name = p.rstrip("/").rsplit("/", 1)[-1]
        return (f"the file {name}" if re.search(r"\.\w{1,5}$", name) else f"the {name} folder") + tail
    t = re.sub(r"(?<![\w/])(?:(?:~|/home/\w+)(?:/[\w.\-]+)+|(?:/[\w.\-]+){2,})/?(?![\w/])", _path, t)
    t = re.sub(r"^\s*\|.*\|\s*$", "", t, flags=re.M)           # tables
    t = re.sub(r"^\s*([-*+]|\d+\.)\s+", "", t, flags=re.M)     # bullets
    t = re.sub(r"[*_#>~|]+", " ", t)                           # markdown marks
    t = re.sub(r"[\U0001F000-\U0001FFFF☀-➿️]", "", t)  # emoji
    t = t.replace("→", " to ").replace("·", ",").replace("–", ", ").replace("—", ", ")
    t = re.sub(r"\s*\n+\s*", ". ", t)
    t = re.sub(r"\s{2,}", " ", t)
    t = re.sub(r"(\s*[.,;:]\s*){2,}", ". ", t).strip(" .")
    words = t.split()
    if len(words) > max_words:
        cut = " ".join(words[:max_words])
        end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
        t = cut[: end + 1] if end > len(cut) * 0.4 else cut + "…"
    return t


def lang_of(t):
    if re.search(r"[؀-ۿ]", t):
        return "ar"
    words = re.findall(r"[a-zàâçéèêëîïôûùüÿœ]+", t.lower())
    hits = sum(w in FR_WORDS for w in words)
    accents = len(re.findall(r"[éèàçêùâîôû]", t.lower()))
    # French needs real evidence: several French words, or accents AND a French word (one "café" in English stays English)
    if words and (hits / len(words) > 0.12 and hits >= 2 or (accents >= 2 and hits >= 1) or (accents >= 1 and hits / len(words) > 0.08 and hits >= 2)):
        return "fr"
    return "en"


def stt_token():
    try:
        return (STATE / "stt-token").read_text().strip()
    except OSError:
        return ""


def tts_server(text, lang, out):
    """Use the always-running speech server (same voice as the orb). Returns False if it's down."""
    q = urllib.parse.urlencode({"text": text, "lang": lang or "", "k": stt_token()})
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:8765/tts?{q}", timeout=30) as r, open(out, "wb") as f:
            f.write(r.read())
        return os.path.getsize(out) > 100
    except Exception:
        return False


def tts_edge(text, lang, conf, out):
    voice = conf.get(f"JARVIS_VOICE_{lang.upper()}", VOICES[lang])
    subprocess.run([EDGE, "--voice", voice, "--rate", conf.get("JARVIS_RATE", "+8%"),
                    "--text", text, "--write-media", out], check=True, capture_output=True, timeout=60)


def tts_eleven(text, conf, out):
    key = conf.get("ELEVENLABS_API_KEY")
    if not key:
        raise RuntimeError("no ELEVENLABS_API_KEY")
    voice = conf.get("ELEVENLABS_VOICE_ID", "JBFqnCBsd6RMkjVDRZzb")  # "George", British male
    req = urllib.request.Request(
        f"https://api.elevenlabs.io/v1/text-to-speech/{voice}?output_format=mp3_44100_128",
        data=json.dumps({"text": text, "model_id": conf.get("ELEVENLABS_MODEL", "eleven_multilingual_v2")}).encode(),
        headers={"xi-api-key": key, "Content-Type": "application/json", "Accept": "audio/mpeg"})
    with urllib.request.urlopen(req, timeout=60) as r, open(out, "wb") as f:
        f.write(r.read())


def stop():
    """Stop the player we started — only if that pid is still our ffplay (pids get reused)."""
    try:
        pid = int(PIDFILE.read_text())
        if b"ffplay" in Path(f"/proc/{pid}/cmdline").read_bytes():
            os.killpg(pid, signal.SIGTERM)
    except Exception:
        pass
    try:
        PIDFILE.unlink()
    except OSError:
        pass


def main():
    args = sys.argv[1:]
    if args[:1] == ["--stop"]:
        stop(); return
    max_words, engine, outfile, force_lang = 70, None, None, None
    while args and args[0].startswith("--"):
        if args[0] == "--max":
            max_words = int(args[1]); args = args[2:]
        elif args[0] == "--engine":
            engine = args[1]; args = args[2:]
        elif args[0] == "--out":
            outfile = args[1]; args = args[2:]
        elif args[0] == "--lang":
            force_lang = args[1] if args[1] in VOICES else None; args = args[2:]
        else:
            print(__doc__); sys.exit(1)
    raw = " ".join(args) if args else sys.stdin.read()
    text = clean(raw, max_words)
    if not text:
        return
    conf = load_conf()
    lang = force_lang or lang_of(text)
    STATE.mkdir(parents=True, exist_ok=True)
    out = outfile or tempfile.NamedTemporaryFile(prefix="jarvis-", suffix=".mp3", delete=False, dir=STATE).name
    try:
        if not engine and tts_server(text, force_lang or "", out):
            pass
        elif (engine or conf.get("JARVIS_TTS", "edge")) == "elevenlabs":
            try:
                tts_eleven(text, conf, out)
            except Exception as e:
                print(f"elevenlabs failed ({e}); using free voice", file=sys.stderr)
                tts_edge(text, lang, conf, out)
        else:
            tts_edge(text, lang, conf, out)
        if outfile:
            return  # synth only; caller plays it
        stop()  # new speech interrupts old
        p = subprocess.Popen(["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", out],
                             start_new_session=True)
        PIDFILE.write_text(str(p.pid))
        p.wait()
        try:
            if PIDFILE.read_text() == str(p.pid):
                PIDFILE.unlink()
        except OSError:
            pass
    finally:
        try:
            if not outfile:
                os.unlink(out)
        except OSError:
            pass


if __name__ == "__main__":
    main()
