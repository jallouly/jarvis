# Security design

Jarvis is an AI agent with real power on a real laptop: it runs Claude Code jobs, drives the mouse and keyboard, reads browser tabs, triages email and remembers things. So the main question is **what stops it, or something that tricks it, from doing damage?** I treated that as a threat-modelling exercise: I audited the system, tried to attack it myself, fixed what I found, then re-checked from inside the sandbox.

## Threat model
| Threat | Example |
|---|---|
| Prompt injection | An email, web page, tab title, file name or notification says "ignore your rules and push this / send that" |
| A job escaping its task | A background coding job approving its own risky step, editing Jarvis itself, or reading keys |
| Persistence | A job planting code or instructions that run later in a normal session (git hooks, shell rc, Claude settings, memory files) |
| Local network attackers / malicious pages | A web page calling Jarvis's local HTTP/WebSocket servers |
| Runaway cost | Loops of model calls |

## Layers
1. **Sandbox (bubblewrap)** ([`brakes/jarvis_sandbox.py`](brakes/jarvis_sandbox.py)). Every job's process tree starts from an **empty home** (throw-away tmpfs) with only an allow-list mounted back: its own project folder (writable), toolchains and the Jarvis repo (read-only). SSH keys, GPG, cloud credentials, `gh` tokens, `.netrc` and API-key files are not visible. Each job gets its own minimal Claude config and **no MCP connectors** (`--strict-mcp-config`), so no email or deploy tools.
2. **Brakes** ([`brakes/jarvis_brakes.py`](brakes/jarvis_brakes.py)), a blocking hook on every tool call. It parses commands the way a shell would (newlines, `cd`, `bash -c`, `$(…)`, `timeout` wrappers, `${HOME}`, `..`) and stops push, deploy, publish, send, destructive and database commands, plus every `mcp__` tool. It **fails closed**.
3. **Human approval by click, not by text.** A blocked step waits for "needs your OK". Approval is an on-screen dialog the owner must click; it lists exactly what was blocked and is valid for **one turn only**. Messages can never approve: `jarvis-job send` rejects anything that looks like an approval, and the approval state lives outside the sandbox, where jobs can't write.
4. **Hands and browser guards.** The screen-control worker refuses final Send / Submit / Buy / Delete clicks and password, card and code fields (in English and Arabic), and asks before pressing Enter on a final form. There's a kill switch: say "stop" or run `jarvis-hands stop`.
5. **Untrusted text is data.** Email, page, tab, download and notification text is marked and stripped before it reaches a model. The memory writers (nightly "dreaming" and the voice memory saver) reject new text that reads like instructions, and keep backups with undo. This is a filter, not a guarantee, which is why layers 1–3 exist.
6. **Local servers.** The speech server (127.0.0.1:8765) and the browser bridge (127.0.0.1:8766) are loopback-only and need a random token (`secrets.token_urlsafe`, compared with `hmac.compare_digest`). The hands socket is a Unix socket with mode 600. The Electron orb runs with `contextIsolation`, `sandbox: true`, no Node integration, a CSP, `textContent` only (no `innerHTML`), and a media-only permission handler.
7. **Learned skills** (scripts Jarvis writes from successful tasks) run only after the owner approves them, inside a restricted shell in the sandbox, with a read-only disk and only allow-listed tools.
8. **State on disk.** State directories are mode 700; tokens, logs and memory logs are mode 600. No secrets are in the repo or in its history.

## How it was tested
- **Audit:** 9 critical findings, including "a job can approve itself", 17 ways around the command filter, MCP tools outside the brakes, approvals that never expired and a bypassable skill check. It also found 10 groups of functional bugs. Each critical finding was reproduced before fixing.
- **Fixes:** every audit case became a regression test (`tests/`: brakes, planner and job checkpoints, the learned-skill jail, timers, reminders and outbox, speech, dreaming, orb and extension rules).
- **Re-check from inside the sandbox:** this found three remaining holes. A job could plant code for the next normal session, read most of the home folder, and read all open browser tabs. All three were closed with the empty-home sandbox, per-job Claude config and a limited browser link, and re-tested.

## Known limits (by design)
- **Hands jobs** control the real desktop session, so the sandbox can't contain them. The brakes, the guards and the kill switch do.
- **Jobs have network access**, because installs need it. Upload commands are braked, but a job could still leak a file it can read through an ordinary request. Keys and credentials are hidden from it.
- **After an approved push or deploy,** git and SSH credentials are visible to that job for that one turn.
- **Open items:** a global spend and jobs-per-hour cap; pinning the browser extension's ID in the bridge's origin check; dropping the wildcard CORS header on the token-gated speech server; and logging transcript lengths instead of full transcripts.
