#!/usr/bin/env python3
"""Local speech-to-text for Jarvis (faster-whisper on the RTX 4050, CPU fallback).

Tiny HTTP server on 127.0.0.1:8765 (localhost only):
  POST /transcribe   body = audio bytes (webm/ogg/wav, anything ffmpeg reads)
                     -> {"text": "...", "lang": "en", "secs": 0.8}
  GET  /health       -> {"ok": true, "device": "cuda", "model": "..."}
Model stays loaded in memory, so each request is ~1 s on GPU.
Env: JARVIS_STT_MODEL (default large-v3-turbo on GPU, small on CPU), JARVIS_STT_PORT.
"""
import asyncio, glob, json, os, site, subprocess, sys, tempfile, time
from urllib.parse import urlparse, parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _cuda_libs():
    # pip-installed cuBLAS/cuDNN live inside site-packages/nvidia/*/lib — ctranslate2 needs them on the path
    libs = []
    for sp in site.getsitepackages():
        libs += glob.glob(os.path.join(sp, "nvidia", "*", "lib"))
    if libs and os.environ.get("_JARVIS_LD") != "1":
        os.environ["LD_LIBRARY_PATH"] = ":".join(libs + [os.environ.get("LD_LIBRARY_PATH", "")])
        os.environ["_JARVIS_LD"] = "1"
        os.execv(sys.executable, [sys.executable] + sys.argv)  # re-exec so the loader sees it


_cuda_libs()
import numpy as np  # noqa: E402
from faster_whisper import WhisperModel  # noqa: E402


def decode(data):
    """Any audio bytes -> 16 kHz mono float32 via ffmpeg (avoids PyAV version issues)."""
    out = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", "pipe:0",
                          "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"],
                         input=data, capture_output=True, timeout=60, check=True).stdout
    return np.frombuffer(out, dtype=np.float32)

PORT = int(os.environ.get("JARVIS_STT_PORT", "8765"))
import hmac, itertools, secrets  # noqa: E402
os.umask(0o077)
# Any web page open in a browser can reach 127.0.0.1. Speaking, transcribing and changing the voice therefore
# need this secret, which only local Jarvis programs can read (jarvis-say, jarvis-voice, the orb).
TOKEN_F = os.path.expanduser("~/.local/state/jarvis/stt-token")
os.makedirs(os.path.dirname(TOKEN_F), exist_ok=True)
if not os.path.exists(TOKEN_F):
    with open(TOKEN_F, "w") as _f:
        _f.write(secrets.token_urlsafe(32))
os.chmod(TOKEN_F, 0o600)
TOKEN = open(TOKEN_F).read().strip()

# ---- text-to-speech: voice catalog + engines (Kokoro local GPU, Microsoft Edge online, ElevenLabs) ----
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "voice"))
import io, threading, wave  # noqa: E402
import jarvis_say as JS  # noqa: E402  (voice config file, text cleanup, language detection)
import edge_tts  # noqa: E402

KOKORO_DIR = os.path.expanduser("~/.local/share/jarvis/kokoro")
CATALOG = [
    # id, label, note
    ("kokoro:bm_george", "George", "British · deep · offline"),
    ("kokoro:bm_lewis", "Lewis", "British · offline"),
    ("kokoro:bm_daniel", "Daniel", "British · calm · offline"),
    ("kokoro:bm_fable", "Fable", "British · storyteller · offline"),
    ("kokoro:am_michael", "Michael", "American · offline"),
    ("kokoro:am_adam", "Adam", "American · deep · offline"),
    ("kokoro:am_onyx", "Onyx", "American · low · offline"),
    ("kokoro:am_fenrir", "Fenrir", "American · strong · offline"),
    ("kokoro:am_puck", "Puck", "American · playful · offline"),
    ("kokoro:bf_emma", "Emma", "British · female · offline"),
    ("kokoro:af_heart", "Heart", "American · female · offline"),
    ("edge:en-GB-RyanNeural", "Ryan", "British · online"),
    ("edge:en-GB-ThomasNeural", "Thomas", "British · online"),
    ("edge:en-US-AndrewMultilingualNeural", "Andrew", "American · warm · speaks FR/AR · online"),
    ("edge:en-US-BrianMultilingualNeural", "Brian", "American · casual · speaks FR/AR · online"),
    ("edge:en-US-GuyNeural", "Guy", "American · news · online"),
    ("edge:en-AU-WilliamNeural", "William", "Australian · online"),
    ("edge:en-US-AvaMultilingualNeural", "Ava", "American · female · speaks FR/AR · online"),
    ("edge:en-GB-SoniaNeural", "Sonia", "British · female · online"),
]
DEFAULT_VOICE = "edge:en-GB-RyanNeural"

_kokoro = None
_kokoro_lock = threading.Lock()


def kokoro():
    global _kokoro
    with _kokoro_lock:
        if _kokoro is None:
            import onnxruntime as ort
            from kokoro_onnx import Kokoro
            sess = ort.InferenceSession(os.path.join(KOKORO_DIR, "kokoro-v1.0.onnx"),
                                        providers=["CUDAExecutionProvider", "CPUExecutionProvider"])
            _kokoro = Kokoro.from_session(sess, os.path.join(KOKORO_DIR, "voices-v1.0.bin"))
            _kokoro.create("Ready.", voice="bm_george", lang="en-gb")  # warm-up
            print(f"kokoro loaded on {sess.get_providers()[0]}", flush=True)
        return _kokoro


def catalog():
    conf = JS.load_conf()
    items = [{"id": i, "label": l, "note": n} for i, l, n in CATALOG
             if not i.startswith("kokoro:") or os.path.exists(os.path.join(KOKORO_DIR, "voices-v1.0.bin"))]
    if conf.get("ELEVENLABS_API_KEY"):
        items.insert(0, {"id": "eleven:" + conf.get("ELEVENLABS_VOICE_ID", "JBFqnCBsd6RMkjVDRZzb"),
                         "label": "ElevenLabs", "note": "your key · premium · online"})
    return items


def current_voice():
    return JS.load_conf().get("JARVIS_VOICE", DEFAULT_VOICE)


def set_voice(vid):
    if vid not in {v["id"] for v in catalog()}:
        raise ValueError("unknown voice")
    path = JS.CONF
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text().splitlines() if path.exists() else []
    lines = [l for l in lines if not l.startswith("JARVIS_VOICE=")] + [f"JARVIS_VOICE={vid}"]
    path.write_text("\n".join(lines) + "\n")


def resolve(lang, vid):
    """-> (engine, voice). Kokoro has no Arabic and one French voice, so those fall back to Edge."""
    engine, _, voice = vid.partition(":")
    multi = "Multilingual" in voice
    if lang == "ar" and not multi:
        return "edge", JS.VOICES["ar"]
    if lang == "fr" and not multi:
        return "edge", JS.VOICES["fr"]
    return engine, voice


def tts(text, lang, vid=None):
    """-> (content_type, iterator of audio bytes)."""
    conf = JS.load_conf()
    text = JS.clean(text, 200)
    if not text:
        return "audio/mpeg", iter(())
    lang = lang if lang in JS.VOICES else JS.lang_of(text)
    engine, voice = resolve(lang, vid or current_voice())
    if engine == "kokoro":
        try:
            samples, sr = kokoro().create(text, voice=voice, speed=1.05, lang="en-gb" if voice.startswith("b") else "en-us")
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
                w.writeframes((np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes())
            return "audio/wav", iter([buf.getvalue()])
        except Exception as e:
            print(f"kokoro failed ({e}); using edge", file=sys.stderr)
            engine, voice = "edge", JS.VOICES.get(lang, JS.VOICES["en"])
    if engine == "eleven":
        try:
            conf = dict(conf, ELEVENLABS_VOICE_ID=voice)
            with tempfile.NamedTemporaryFile(suffix=".mp3") as f:
                JS.tts_eleven(text, conf, f.name)
                return "audio/mpeg", iter([open(f.name, "rb").read()])
        except Exception as e:
            print(f"elevenlabs failed ({e}); using edge", file=sys.stderr)
            engine, voice = "edge", JS.VOICES.get(lang, JS.VOICES["en"])

    def kokoro_fallback(why):
        """Edge needs the internet. Offline (or when Microsoft fails) Jarvis still talks with the local voice."""
        if lang == "ar" or not os.path.exists(os.path.join(KOKORO_DIR, "voices-v1.0.bin")):
            raise RuntimeError(f"online voice failed ({why}) and no local voice can say this")
        print(f"edge failed ({why}); using the local Kokoro voice", file=sys.stderr, flush=True)
        samples, sr = kokoro().create(text, voice="bm_george", speed=1.05, lang="fr-fr" if lang == "fr" else "en-gb")
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
            w.writeframes((np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes())
        return "audio/wav", iter([buf.getvalue()])

    err = []

    def edge_iter():  # stream chunks as Microsoft generates them
        q, done = [], threading.Event()
        cond = threading.Condition()

        async def run():
            comm = edge_tts.Communicate(text, voice, rate=conf.get("JARVIS_RATE", "+8%"))
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    with cond:
                        q.append(chunk["data"]); cond.notify()

        def worker():
            try:
                asyncio.run(run())
            except Exception as e:
                err.append(str(e)[:120] or type(e).__name__)
            finally:
                with cond:
                    done.set(); cond.notify()
        threading.Thread(target=worker, daemon=True).start()
        while True:
            with cond:
                waited = 0
                while not q and not done.is_set():
                    cond.wait(1); waited += 1
                    if waited > 12:                      # no audio for 12 s: treat as failed
                        err.append("timeout"); return
                if q:
                    data = q.pop(0)
                elif done.is_set():
                    return
            yield data
    gen = edge_iter()
    first = next(gen, None)                 # wait for the first audio chunk: only then do we know Edge works
    if first is None:
        return kokoro_fallback(err[0] if err else "no audio")
    return "audio/mpeg", itertools.chain([first], gen)


# load Kokoro in the background so the first answer doesn't wait for it
if os.path.exists(os.path.join(KOKORO_DIR, "voices-v1.0.bin")):
    threading.Thread(target=kokoro, daemon=True).start()


def load():
    try:
        name = os.environ.get("JARVIS_STT_MODEL", "large-v3-turbo")
        return WhisperModel(name, device="cuda", compute_type="float16"), "cuda", name
    except Exception as e:
        print(f"GPU load failed ({e}); using CPU", file=sys.stderr)
        name = os.environ.get("JARVIS_STT_MODEL", "small")
        return WhisperModel(name, device="cpu", compute_type="int8"), "cpu", name


MODEL, DEVICE, NAME = load()
# Bias the decoder toward the owner's vocabulary (names, course codes, project names) without forcing a
# language. Set JARVIS_STT_VOCAB to a comma-separated list of words Whisper tends to mishear.
PROMPT = os.environ.get("JARVIS_STT_VOCAB", "Jarvis, Claude, Moodle.")


class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def allowed(self, q=None):
        given = self.headers.get("X-Jarvis-Token") or ((q or {}).get("k") or [""])[0]
        if hmac.compare_digest(given.encode(), TOKEN.encode()):
            return True
        self._send(403, {"error": "missing or wrong token (local Jarvis programs read ~/.local/state/jarvis/stt-token)"})
        return False

    def do_OPTIONS(self):                       # no cross-origin preflight is ever approved
        self._send(403, {"error": "not allowed"})

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/tts", "/voice") and not self.allowed(q):
            return
        if u.path == "/tts":
            text, lang, vid = q.get("text", [""])[0], q.get("lang", [""])[0], q.get("voice", [None])[0]
            try:
                ctype, chunks = tts(text, lang, vid)
            except Exception as e:
                return self._send(500, {"error": str(e)})
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                for c in chunks:
                    self.wfile.write(c); self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass  # player stopped (barge-in)
            return
        if u.path == "/voices":
            return self._send(200, {"current": current_voice(), "voices": catalog()})
        if u.path == "/voice":  # /voice?set=<id>
            try:
                set_voice(q.get("set", [""])[0])
                if current_voice().startswith("kokoro:"):
                    threading.Thread(target=kokoro, daemon=True).start()
                return self._send(200, {"ok": True, "current": current_voice()})
            except Exception as e:
                return self._send(400, {"error": str(e)})
        if self.path == "/health":
            self._send(200, {"ok": True, "device": DEVICE, "model": NAME})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        if u.path != "/transcribe":
            return self._send(404, {"error": "not found"})
        if not self.allowed(parse_qs(u.query)):
            return
        n = int(self.headers.get("Content-Length", 0))
        if not 0 < n < 50_000_000:
            return self._send(400, {"error": "bad length"})
        data = self.rfile.read(n)
        t0 = time.time()
        try:
            audio = decode(data)
            if audio.size < 16000 * 0.3:
                return self._send(200, {"text": "", "lang": "", "secs": 0})
            segs, info = MODEL.transcribe(audio, beam_size=1, vad_filter=True,
                                          initial_prompt=PROMPT, condition_on_previous_text=False)
            text = " ".join(s.text.strip() for s in segs).strip()
        except Exception as e:
            return self._send(500, {"error": str(e)})
        self._send(200, {"text": text, "lang": info.language, "secs": round(time.time() - t0, 2)})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"jarvis-stt on 127.0.0.1:{PORT} ({DEVICE}, {NAME})", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
