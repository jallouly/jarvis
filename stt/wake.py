#!/usr/bin/env python3
"""jarvis-wake — say "Hey Jarvis" and the orb opens and listens. 100% offline (openWakeWord).

Listens to the default mic through `pw-record` (16 kHz mono), runs the bundled hey_jarvis model
on 80 ms frames (~1–3 % CPU), and on a hit runs `jarvis-orb --open`. Nothing is recorded or sent.
Env: JARVIS_WAKE_THRESHOLD (default 0.5).
"""
import os, subprocess, sys, time, shutil
import numpy as np
from openwakeword.model import Model
import openwakeword

MODELS = os.path.join(os.path.dirname(openwakeword.__file__), "resources", "models")
THRESH = float(os.environ.get("JARVIS_WAKE_THRESHOLD", "0.5"))
ORB = os.path.expanduser("~/.local/bin/jarvis-orb")
FRAME = 1280  # 80 ms at 16 kHz
TARGET = 2500.0   # speech RMS the model was trained around
GAIN_MAX = float(os.environ.get("JARVIS_WAKE_GAIN_MAX", "10"))


def main():
    model = Model(wakeword_model_paths=[os.path.join(MODELS, "hey_jarvis_v0.1.onnx")])
    rec = subprocess.Popen(["pw-record", "--rate", "16000", "--channels", "1", "--format", "s16", "-"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    print(f"jarvis-wake listening (threshold {THRESH})", flush=True)
    last = 0.0
    env = 300.0
    nbytes = FRAME * 2
    while True:
        buf = rec.stdout.read(nbytes)
        if not buf or len(buf) < nbytes:
            sys.exit("mic stream ended")
        x = np.frombuffer(buf, dtype=np.int16).astype(np.float32)
        # automatic gain: his mic input sits at ~15 % volume, so lift quiet speech to a normal level
        rms = float(np.sqrt(np.mean(x * x))) + 1e-6
        env = env * 0.95 + rms * 0.05 if rms > 150 else env
        gain = min(GAIN_MAX, max(1.0, TARGET / max(env, 1.0)))
        scores = model.predict(np.clip(x * gain, -32768, 32767).astype(np.int16))
        score = max(scores.values()) if scores else 0
        if score >= THRESH and time.time() - last > 3:
            last = time.time()
            print(f"wake word ({score:.2f})", flush=True)
            # in its own systemd scope: turning the wake word off must not kill the orb (and its jobs) it opened
            cmd = [ORB, "--open"]
            if shutil.which("systemd-run"):
                cmd = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--"] + cmd
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            model.reset()


if __name__ == "__main__":
    main()
