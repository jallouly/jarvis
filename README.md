# Jarvis: A Voice AI Agent That Runs My Laptop, Safely

Jarvis is my personal AI assistant for Ubuntu. You click a floating orb or say "Hey Jarvis", talk, and it answers out loud in English, French or Arabic. It can also do real work. It starts background **Claude Code / Antigravity coding jobs**, **drives the mouse and keyboard** while you watch, reads and drives **browser tabs**, plans multi-step **missions**, triages **email** (drafts only), pings you about **deadlines and classes**, and **learns reusable skills** from tasks it has done.

An agent with that much power is a security problem. Most of the engineering here is about **containing it**: a bubblewrap sandbox per job, a command-parsing "brakes" hook, click-to-approve for risky steps, prompt-injection filtering, and token-protected local servers. I audited it, attacked it, fixed it and re-checked it. **See [SECURITY.md](SECURITY.md).**

```
 voice / orb ─► STT (faster-whisper, local GPU) ─► Claude (persona + tools) ─► TTS (edge-tts / local)
                                                     │
            ┌──────────────┬─────────────┬───────────┼──────────────┬──────────────┐
         jobs (sandboxed  hands (screen  browser     planner        senses (downloads,
         Claude Code /    control, kill  link (MV3   (missions →    USB, network, battery;
         Antigravity)     switch)        extension)  workers)       rules, no AI)
            └──────── brakes hook + click approval + outbox (quiet hours, digests) ────────┘
```

**Stack:** Python · Node/Electron · bubblewrap · systemd user services · faster-whisper · openWakeWord · edge-tts · MCP server (22 tools) · Chrome MV3 extension · Claude Code / Claude API

> This is a sanitized public copy: personal data, my timetable, memory and contacts are removed, and the code uses "the owner" wherever it used my name. It's built for my own laptop (GNOME on Wayland, Brave), so expect to adapt paths and services.

## Components
| Piece | What it does | Cost |
|---|---|---|
| `pa-remind` (`reminders/pa_remind.py`) + systemd user timer (every 5 min) | Deadline pings 48h / 24h / 3h before each item in the exams file (`$PA_EXAMS`); class pings 15 min before each class in `config/timetable.json`. Quiet 22:00–00:00. Desktop notification + optional phone hook `~/.local/bin/pa-phone-notify "<title>" "<body>"`. | 0 credits |
| `/jarvis` skill (`skills/jarvis/SKILL.md`, symlinked to `~/.claude/skills/jarvis`) | `/jarvis` = what needs you now · `/jarvis mail` = triage + reply drafts · `/jarvis week` | small |
| Scheduled task `email-triage` (daily 18:00) | Runs `/jarvis mail`: Gmail drafts only, never sends; pings you if something needs you | 1 short run/day |
| Voice: `jarvis-say` (`voice/jarvis_say.py`) | Jarvis talks. Free Microsoft neural voices via `edge-tts` (British EN / French / Tunisian Arabic, picked per message). ElevenLabs ready: set key + `JARVIS_TTS=elevenlabs` in `~/.config/jarvis/voice.env`. Speaks urgent (3h) deadline pings, class pings, /jarvis summaries, morning brief | 0 credits |
| Voice mode: `jarvis-voice on/off` + Stop hook in `~/.claude/settings.json` | When ON, every Claude reply is read aloud (short). You talk with any dictation tool, Jarvis answers by voice | 0 extra |
| **Jarvis Orb** (`orb/`, Electron) + `jarvis-stt` service (`stt/`, faster-whisper large-v3-turbo on GPU, localhost:8765) | Floating dot (bottom-right, drag to move). Click once → talk → it stops when you stop → answers out loud, streaming (first audio ~3–5 s). One warm `claude -p` stream-json process (Haiku) with deadlines pre-fetched. Can open apps/sites/folders (`jarvis-open`), control music/volume (`jarvis-media`, `pactl`), start background jobs (`jarvis-task`, Auto mode, pings+speaks when done). Read-only Gmail/Calendar + drafts; never sends. Log: `~/.local/state/jarvis/orb.log` | Haiku per question |
| **Center orb** (`orb/core/`) | Click the dot / hotkey → small transparent Jarvis orb in the middle of the screen (no window, no panels). One click starts a conversation that keeps listening — while thinking, while talking (cut in any time), and after. Say "stop" (shut up) or "goodbye" (close); click/Esc to close; auto-sleeps after 3 min silence. Voice streams from `jarvis-stt` `/tts` (first audio ~0.4 s) | — |
| **Jobs** `jarvis-job` (`jobs/jarvis_job.py`) | Jarvis is the boss of Claude Code + Antigravity: `start` (git checkpoint first, sandboxed `claude -p --permission-mode auto` or `ai-worker agy`), `send` follow-ups/approvals into the same session, `list/status/stop/show/attach/undo`. Never push/deploy/send without "click approval (`jarvis-job approve`)". Pings + speaks when done. State: `~/.local/state/jarvis/jobs/` | Claude: Sonnet credits · agy: his subscription |
| **Remember me** (`orb/remember.js`) | When a conversation ends (orb closed / 30 min idle / quit), Haiku reads it and saves new lasting facts into the memory folder (only there; no shell). Log: `~/.local/state/jarvis/memory-log.md` | Haiku, 1 call per conversation |
| **Echo cancel** (disabled) | PipeWire AEC pair made Jarvis's voice choppy (playback tied to mic timing) → removed; config kept as `audio/*.disabled`. Software echo protection (echo filter, cut-in words, loop breaker) instead | 0 |
| **Wake word** `jarvis-wake on/off` (`stt/wake.py`, service `jarvis-wake`) | Say "Hey Jarvis" → orb opens and listens. openWakeWord, offline, auto-gain for his quiet mic | 0 |
| **Screen vision** `jarvis-screen` (`voice/jarvis_screen.py`) | Only when asked ("look at my screen", "what's this error"): one frame via GNOME's ScreenCast portal with a remembered permission (token in `~/.local/state/jarvis/screen/token`, delete to revoke); orb hides for the shot; Haiku reads the image | Haiku image |
| **Play** `jarvis-play youtube "<what>"` / `jarvis-play tidal` | Finds the first real YouTube video and opens it playing in a NEW browser window (new tabs stayed hidden behind other windows) | 0 |
| **Hands** `jarvis-hands` (`hands/jarvis_hands.py`) + `jarvis-job --worker hands` | Jarvis operates the real screen while you watch: look (screenshot) → click / type / scroll / keys → look again. GNOME RemoteDesktop portal, permission remembered (token `~/.local/state/jarvis/hands/token`, delete to revoke); GNOME shows its screen-share indicator while Jarvis has control; control is released when the job ends (or after 3 idle min). Typing is pasted (works with us/fr/ara layouts, any language; your clipboard is restored). Safety: must look after clicking before typing (enforced); never types passwords/cards/codes, never presses final send/buy/delete/submit or changes settings without a click approval (`jarvis-job approve`); every action logged in `~/.local/state/jarvis/hands/actions.log`. **Kill switch:** say "stop" / "hands off" to the orb, click GNOME's indicator, or `jarvis-hands stop` / `jarvis-job stop --hands` (blocks hands until the next hands job). Orb moves to the bottom-right corner while hands work. Test: YouTube search job done in 26 s | Sonnet (≈1.5k tokens per look) |
| **Senses** `jarvis-senses` (`senses/jarvis_senses.py`, user service `jarvis-senses`, rules `config/senses.json`) | Event bus — knows what happens at the source, not from pixels, no AI, no root: downloads finished (kernel inotify; browser rename → ~0.2 s), new files in `~/University` (`$JARVIS_UNI_DIR`), desktop apps start/exit, USB devices (drone FCs/radios recognised by vendor ID), every desktop notification, music track/play state (MPRIS), battery, network down/up, screen lock (away/back). Plain rules → log / notify / speak. Orb gets `jarvis-senses now` as live context every message; hands jobs use `jarvis-senses wait …` instead of screenshot polling. Log `~/.local/state/jarvis/senses/events.jsonl` (600, trimmed to 2000) | 0 credits |
| **Brave link** `jarvis-browser` (`browser/`: bridge in the senses daemon + MV3 extension "Jarvis Senses", loaded unpacked from `browser/extension`) | Jarvis reads and drives pages from inside Brave (Chromium 136+ blocks the debugging port on real profiles, so: extension ↔ ws://127.0.0.1:8766, secret token in `~/.local/state/jarvis/browser/token` + git-ignored `extension/config.js`, Origin checked). Reads a full page (numbered buttons/links/fields + text) in ~0.08 s vs ~3 s for screenshot+vision. Events: tab switch, page load, download start/done/failed → senses. Safety in the extension: never fills password/card/OTP fields; send/buy/delete/confirm-type clicks and login-form submits need `--confirmed`; closes only tabs Jarvis opened; incognito ignored. Update: edit `extension/` then `jarvis-browser reload` | 0 credits |
| **Planner brain** `jarvis-plan` (`planner/jarvis_plan.py`) | Big goals → missions. Fable 5.2 (lean `claude -p`: own system prompt, read/search tools only, no MCP → ~$0.04 overhead instead of ~$0.88; Opus fallback) plans 2–12 steps and picks a worker per step: `agy` (free, his subscription), `claude` (Sonnet/Opus job), `hands` (screen + Brave), `you` (only the owner). Speaks the plan, waits for "go". Runner starts steps by dependency (max 2 at once, never two in one folder, one hands step at a time), passes earlier results forward, pauses on "needs your OK", re-plans after a failed step (max 2), ends with a spoken Sonnet report. First mission: FPV battery tracker — planned in 16 s for $0.15, built by Antigravity, tested via the Brave link | Fable ~$0.15/plan + workers |
| **Muscle memory** `jarvis-skill` (`muscle/jarvis_skill.py`, recipes in `skills/learned/`) | After a hands job succeeds, Sonnet (lean, ~$0.01–0.03) turns its action trace (`jobs/<id>/trace.jsonl`) into a skill folder (Anthropic format: `SKILL.md` + `scripts/run.sh`) → pending until the owner approves → symlinked to `~/.claude/skills/jarvis-<name>` (only name + description in context until used). Replays with no AI in seconds; exit 3 = its own check failed → redo with AI and re-learn. Scripts are statically checked (only jarvis-* + shell helpers; no `--confirmed`, sudo, rm, curl, eval, backticks) at learn time and before every run. Browser recipes click/fill by label (`jarvis-browser click "Search"`) | ~$0.02 per learned skill, $0 per replay |
| **Skill tests** `jarvis-skill test [name\|--all] [--triggers] [--report]` (`muscle/skill_tests.py`) | Like Anthropic's skill-creator evals: each learned skill has `tests.json` (the learner writes it): replay runs with no AI (exit 0 + expected output; Brave-based skills are *skipped*, not failed, when Brave is closed) + trigger evals — one lean Haiku call routes every test request across all skill descriptions plus decoy abilities; "triggers" must pick the skill, "non_triggers" must not. Results in `tests-last.json`. Weekly: `jarvis-skill-tests.timer` (Sun 11:00) → outbox quiet note if fine, asks to re-learn if broken. First run: 4.4 s replay, 6/6 triggers, $0.0004 | ~$0.0005/week |
| **Smart zone** (orb) | Past ~60k tokens (`JARVIS_HANDOFF_TOKENS`) the day conversation is summarised by Haiku (150 words) and continued in a fresh session — models get worse as context fills | 1 Haiku call |
| **Missions: grill + verify** | Planner lists 2–4 key decisions with its recommended answers (spoken with the plan; change any by voice → `jarvis-plan answer`). Every build step must prove it works; missions end with a fresh-context Sonnet "Verify" step (serves web pages on 127.0.0.1 and tries them via the Brave link); a FAIL re-plans the fix | — |
| **Safety layers** (`brakes/`) | 1) **Sandbox** (`jarvis_sandbox.py`, bubblewrap): every job's whole process tree starts from an **empty home** (a throw-away tmpfs) with only an allow-list put back: its own folder (writable), toolchains and the Jarvis repo (read-only), package caches (writable). Documents, other projects, `~/.config`, shell history, keys and browser profiles are simply not there. Claude Code gets a **private config folder per job** (only the Claude login is copied in, not connector tokens; a refreshed login is synced back), so a job can't plant MCP servers, rules or memory for later sessions. Own PID/IPC/UTS namespaces (it can't see or signal his processes); `/tmp`, `/var/tmp`, `/media`, `/mnt` private; disk read-only; no MCP connectors (`--strict-mcp-config`); `~` and the Jarvis repo are refused as job folders. Code jobs get a **limited Brave link** (per-turn token: only tabs the job opened, only localhost pages). 2) **Brakes hook** (`jarvis_brakes.py`, PreToolUse): reads each command like a shell and stops push / deploy / send / destroy / db actions, plus things that are never allowed (sudo, Jarvis's own controls, systemd-run, MCP tools, edits outside the folder). 3) **Approval by click**: `jarvis-job approve <job>` shows a dialog on the screen; only a click on "Approve once" unlocks the listed categories, for that job's next turn only. Messages can never approve. The categories in the dialog are computed by the runner from the tool calls it saw, never from files the job can write. 4) **Caps**: $5 and 45 min per turn (`JARVIS_JOB_BUDGET_USD`, `JARVIS_JOB_MAX_MIN`). Learned skills run in a restricted shell inside a sandbox with the home folder hidden. Limits: hands jobs drive the real screen and keep the desktop session, so rules + brakes + kill switch hold them, not the sandbox; jobs keep network access | 0 credits |
| **Outbox** `jarvis-outbox` (`outbox/`) | Every `pa-remind notify` goes through it. Levels: urgent (now, spoken) · ask (needs him: now; held if away) · speak (results: spoken if he's here, else held) · fyi (desktop only, held if away). Same message within 30 min dropped. While away (screen locked) / quiet hours → held, then ONE "While you were away (N)" digest on unlock (senses `user.back`) or when quiet hours end (pa-remind run). Log = what Jarvis already told him | 0 |
| **Timers** `jarvis-later` (`outbox/jarvis_later.py`) | Follow-ups Jarvis sets itself: `add "thursday 10:00" "check if Sam paid" --think` (a Sonnet job checks and reports) or plain reminders, `--every "1 week"`. Ticked every 30 s by the senses daemon | 0 (plain) |
| **Jarvis MCP server** (`mcp/jarvis_mcp.py`, MCP SDK 2.x `MCPServer`, own venv) | Registered user-wide (`claude mcp add --scope user jarvis`), so every Claude Code session — including ones he drives from his phone with Remote Control — gets 22 typed tools: senses_now/recent, what_did_i_miss, deadlines, brave_tabs/read_page, start_job/jobs_list/job_status/job_review/job_send/stop_job, approve_job_action (separate, marked destructive so the app asks him; `job_send` refuses "confirms"), hands_stop, start_mission/missions_list/mission_show/mission_control, remind_later/timers_list, skills_list/run_skill. stdio only — nothing listens on the network; it just calls the jarvis-* commands, so all brakes/rules still apply. Test: fresh Haiku session answered "what's happening + next deadline" for $0.01 | per use |
| **Dreaming** `jarvis-dream` (`dream/jarvis_dream.py`, timer 03:30) | Nightly memory tidy (from the "always-on agents" talk): Sonnet (lean, read-only tools, ~$0.15–0.20) reads the memory folder + the week's signals (outbox log, jobs, missions, timers, skills, voice-memory log) and PROPOSES JSON changes — fix stale facts, consolidate append-logs, merge duplicates, keep MEMORY.md a clean index, remove copies of look-up-able data, note 1–3 patterns. This script checks + applies inside the memory folder: backup first (14 kept), rewrites rejected if they drop front-matter, shrink <30% or lose >20% of `code` identifiers (one retry with the lost list), deletes only when merged into a rewritten file, index must link every file. Skips when nothing changed (<7 days). `--dry` / `--apply-dry` / `last` / `undo`. First real dream: marked the past NET302 deadline, removed a plain-text demo password from memory, refused a consolidation that would have dropped 25 details | ~$0.15/night when memory changed |
| Scheduled task `morning-brief` (weekdays 07:30) | Now takes deadlines from `pa-remind status` instead of memory files | existing |

## Commands
```
pa-remind status [days]   # deadlines + next classes
pa-remind test            # test notification
pa-remind notify "t" "b"  # manual ping (--speak to say it)
pa-remind done NET302 lab # submitted -> stop pinging
jarvis-say "text"         # speak ; jarvis-say --stop
jarvis-voice on|off       # read every Claude reply aloud
jarvis-orb [--toggle|--quit]   # start orb / start listening / quit
jarvis-open spotify|URL|path   # open anything
jarvis-media play|next|...     # music (TIDAL/Spotify/browser)
jarvis-job start --dir F --worker claude|agy "task"   # background job
jarvis-job start --worker hands "do X on my screen"   # Jarvis drives mouse+keyboard
jarvis-hands look | click X Y | type "text" | key ctrl+l | scroll X Y down | zoom ...
jarvis-senses now | recent 20 [--type download] | wait download.done --timeout 300
jarvis-plan start "goal" | go <m> | show <m> | answer <m> "x" | done <m> | list | stop <m>
jarvis-later add "tomorrow 9am" "what" [--think] [--every "1 day"] | list | cancel <words>
jarvis-outbox recent | held | flush
jarvis-dream [--dry] | --apply-dry | last | undo
jarvis-skill list | show X | approve X | reject X | run X args | learn <job>
jarvis-browser page | tabs | open URL --new | click N | fill N "x" | close ID | reload
jarvis-hands stop         # KILL SWITCH (or say "stop"/"hands off" to the orb)
jarvis-job list | send <job> "msg" | review | diff | keep | undo | show | attach
jarvis-wake on|off        # "Hey Jarvis"
jarvis-screen             # screenshot path (for Jarvis to look at)
jarvis-play youtube "song" | tidal
jarvis-voice list|set george
systemctl --user status jarvis-stt
journalctl --user -u pa-remind -n 20
cat ~/.local/state/pa-remind/log.txt
```

## Edit
- Timetable / ping times / quiet hours / semester end: `config/timetable.json` (re-read every run). Add holidays to `no_class_dates`.
- New semester: update `semester_active_until`, classes, and the exams path in `pa_remind.py` (`EXAMS`, or env `PA_EXAMS`).
- Reinstall links + timer: `./install.sh`

## Rules
Never sends email/messages without the owner's OK in chat. Email content never goes to Gemini/agy/local workers.

## Install / rebuild on a new laptop
`./install.sh` links every command, unit and skill, builds the venvs (`mcp/`, `stt/` from `stt/requirements.txt`), downloads the offline voice and enables the services. `./install.sh --check` only reports what is missing.

## Tests
`tests/run.sh` — syntax of every source file, lint (ruff/shellcheck when installed) and six suites: brakes, planner + job checkpoints, learned-skill jail, timers/reminders/outbox/speech/dream, orb + extension rules, and the sandbox re-check regressions (incl. live sandbox probes). No AI calls; everything runs in a scratch home folder.

## Security
Threat model, safety layers, how it was attacked and tested, and known limits: [SECURITY.md](SECURITY.md).

## Author
**Mohamed Aziz Jallouli**, Cyber Security Engineering student. [LinkedIn](https://www.linkedin.com/in/mohamed-aziz-jallouli) · [GitHub](https://github.com/jallouly)

## License
MIT. See [LICENSE](LICENSE).
