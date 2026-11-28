#!/usr/bin/env bash
# Installs / repairs every Jarvis piece on this machine from this repo. Safe to run again at any time.
#   ./install.sh            link commands, units, skills; build what is missing; enable services
#   ./install.sh --check    only report what is missing (changes nothing)
set -euo pipefail
R="$(cd "$(dirname "$0")" && pwd)"
CHECK=0; [ "${1:-}" = "--check" ] && CHECK=1
BIN="$HOME/.local/bin"; UNITS="$HOME/.config/systemd/user"; SKILLS="$HOME/.claude/skills"
say() { printf '%s\n' "$*"; }
missing=0
need() { command -v "$1" >/dev/null 2>&1 || { say "MISSING: $1  ($2)"; missing=1; }; }

# ---- 1. system tools Jarvis relies on
need python3 "sudo apt install python3 python3-gi"
need bwrap "sudo apt install bubblewrap   # the job + skill sandbox; jobs refuse to start without it"
need zenity "sudo apt install zenity       # the Approve dialog"
need git "sudo apt install git"
need node "node 18+ (for the orb): https://nodejs.org or fnm"
need ffplay "sudo apt install ffmpeg        # spoken pings"
need notify-send "sudo apt install libnotify-bin"
need uv "curl -LsSf https://astral.sh/uv/install.sh | sh   # builds the Python venvs"
need claude "Claude Code CLI"
need wl-copy "sudo apt install wl-clipboard  # jarvis-hands typing"
[ "$CHECK" = 1 ] && { [ "$missing" = 0 ] && say "all system tools present"; }

link() {  # link <target in repo> <link path>
  if [ "$CHECK" = 1 ]; then
    [ "$(readlink -f "$2" 2>/dev/null)" = "$(readlink -f "$1")" ] || { say "MISSING link: $2"; missing=1; }
  else
    ln -sfn "$1" "$2"
  fi
}

# ---- 2. commands
[ "$CHECK" = 1 ] || mkdir -p "$BIN" "$UNITS" "$SKILLS" "$HOME/.local/share/applications"
while read -r name target; do link "$R/$target" "$BIN/$name"; done <<'LIST'
pa-remind reminders/pa_remind.py
pa-phone-notify reminders/pa-phone-notify
jarvis-say voice/jarvis_say.py
jarvis-voice voice/jarvis_voice.py
jarvis-open voice/jarvis_open.py
jarvis-play voice/jarvis_play.py
jarvis-media voice/jarvis-media
jarvis-screen voice/jarvis_screen.py
jarvis-wake voice/jarvis-wake
jarvis-orb orb/jarvis-orb
jarvis-job jobs/jarvis_job.py
jarvis-plan planner/jarvis_plan.py
jarvis-hands hands/jarvis_hands.py
jarvis-senses senses/jarvis_senses.py
jarvis-browser browser/jarvis_browser.py
jarvis-skill muscle/jarvis_skill.py
jarvis-outbox outbox/jarvis_outbox.py
jarvis-later outbox/jarvis_later.py
jarvis-dream dream/jarvis_dream.py
LIST
[ "$CHECK" = 1 ] || rm -f "$BIN/jarvis-task"          # removed (was an alias of `jarvis-job start`)
link "$R/orb/jarvis-orb.desktop" "$HOME/.local/share/applications/jarvis-orb.desktop"

# ---- 3. skills (the /jarvis skill + every APPROVED learned skill; never _pending)
[ -d "$R/skills/jarvis" ] && link "$R/skills/jarvis" "$SKILLS/jarvis"
for s in "$R"/skills/learned/*/; do
  n="$(basename "$s")"
  case "$n" in _*|.*) continue ;; esac
  [ -f "$s/SKILL.md" ] && link "${s%/}" "$SKILLS/jarvis-$n"
done

# ---- 4. things that are built, not linked
if [ ! -x "$R/orb/node_modules/.bin/electron" ]; then
  if [ "$CHECK" = 1 ]; then say "MISSING: orb/node_modules (cd orb && npm ci)"; missing=1; else (cd "$R/orb" && npm ci); fi
fi
if [ ! -x "$R/mcp/.venv/bin/python" ]; then
  if [ "$CHECK" = 1 ]; then say "MISSING: mcp/.venv"; missing=1
  else uv venv -q "$R/mcp/.venv" && uv pip install -q --python "$R/mcp/.venv/bin/python" -r "$R/mcp/requirements.txt"; fi
fi
if [ ! -x "$R/stt/.venv/bin/python" ]; then          # ~3.7 GB (GPU speech-to-text + voices + wake word)
  if [ "$CHECK" = 1 ]; then say "MISSING: stt/.venv (speech)"; missing=1
  else uv venv -q --python 3.12 "$R/stt/.venv" && uv pip install --python "$R/stt/.venv/bin/python" -r "$R/stt/requirements.txt"; fi
fi
K="$HOME/.local/share/jarvis/kokoro"                # local (offline) voice model files
for f in kokoro-v1.0.onnx voices-v1.0.bin; do
  if [ ! -s "$K/$f" ]; then
    if [ "$CHECK" = 1 ]; then say "MISSING: $K/$f (offline voice)"; missing=1
    else mkdir -p "$K" && curl -fL --retry 2 -o "$K/$f" "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/$f" \
           || say "could not download $f — Jarvis still talks with the online voice"; fi
  fi
done
command -v edge-tts >/dev/null 2>&1 || { [ "$CHECK" = 1 ] && { say "MISSING: edge-tts (uv tool install edge-tts)"; missing=1; } || uv tool install edge-tts; }

# ---- 5. services and timers
for u in pa-remind.service pa-remind.timer jarvis-senses.service jarvis-stt.service jarvis-wake.service \
         jarvis-skill-tests.service jarvis-skill-tests.timer jarvis-dream.service jarvis-dream.timer; do
  link "$R/systemd/$u" "$UNITS/$u"
done
if [ "$CHECK" = 1 ]; then
  for u in pa-remind.timer jarvis-senses.service jarvis-stt.service jarvis-skill-tests.timer jarvis-dream.timer; do
    systemctl --user is-enabled --quiet "$u" 2>/dev/null || { say "NOT ENABLED: $u"; missing=1; }
  done
  python3 "$R/brakes/jarvis_sandbox.py" --check || missing=1
  [ "$missing" = 0 ] && say "Jarvis install is complete" || say "run ./install.sh to fix the items above"
  exit "$missing"
fi
systemctl --user daemon-reload
systemctl --user enable --now pa-remind.timer jarvis-senses.service jarvis-stt.service jarvis-skill-tests.timer jarvis-dream.timer
# the wake word is his choice (jarvis-wake on|off): linked, not force-enabled

# ---- 6. Jarvis MCP server for every Claude Code session (incl. phone via Remote Control)
claude mcp list 2>/dev/null | grep -q '^jarvis:' || claude mcp add --scope user jarvis -- "$R/mcp/.venv/bin/python" "$R/mcp/jarvis_mcp.py"

python3 "$R/brakes/jarvis_sandbox.py" --check || true
say "installed. reminders timer: $(systemctl --user is-active pa-remind.timer) · senses: $(systemctl --user is-active jarvis-senses) · speech: $(systemctl --user is-active jarvis-stt)"
say "Still by hand, once: load browser/extension unpacked in Brave (brave://extensions, Developer mode);"
say "  voice-mode Stop hook in ~/.claude/settings.json: \"\$HOME/.local/bin/jarvis-voice hook\"; phone pings: see reminders/pa-phone-notify."
