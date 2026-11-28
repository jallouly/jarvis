#!/usr/bin/env python3
"""Learned skills: the static check (audit A7 cases) and the run-time jail (restricted shell in a sandbox)."""
import importlib.util, os, sys, tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("sk", REPO / "muscle/jarvis_skill.py")
K = importlib.util.module_from_spec(spec); spec.loader.exec_module(K)
fails = 0


def check(label, cond, extra=""):
    global fails
    fails += not cond
    print(f"{'ok  ' if cond else 'FAIL'} {label} {extra}")


for bad in ['x=1 python3 -c "print(1)"', 'out=$(python3 -c "print(1)")', "if python3 evil.py; then echo hi; fi",
            "find / -exec python3 evil.py {} +", "find ~/Documents -type f -delete", "sed -i 's/a/b/' ~/.bashrc",
            "$1 --anything", "export PATH=/tmp/evil:$PATH", "jarvis-browser click Send --confirmed", "echo hi > ~/.bashrc",
            "/usr/bin/python3 x.py", "jarvis-hands arm", "jarvis-job start x", "echo `id`", "eval \"$1\""]:
    check(f"static check rejects: {bad}", K.check_script("#!/usr/bin/env bash\nset -u\n" + bad + "\n") is not None)
good = (REPO / "skills/learned/duckduckgo-first-result/scripts/run.sh").read_text()
check("static check accepts the approved DuckDuckGo skill", K.check_script(good) is None, str(K.check_script(good)))
check("static check accepts loops, functions and case", K.check_script(
    'set -u\nfail() { echo "CHECK FAILED: $1"; exit 3; }\nfor i in 1 2 3; do\n  jarvis-browser page --text 500 | grep -qi "ok" && break\n  sleep 1\ndone\n'
    'case "$1" in\n  a) echo A ;;\n  *) fail "nope" ;;\nesac\n') is None)

if K.sandbox.available():
    with tempfile.TemporaryDirectory(dir=REPO / "tests") as td:
        marker = Path.home() / ".jarvis-skill-escape-test"
        s = Path(td) / "run.sh"
        s.write_text("\n".join([
            "echo start",
            f"echo x > {marker}",                       # redirection: refused by the restricted shell
            f"/usr/bin/touch {marker}",                 # a path in a command name: refused
            "python3 -c 'print(1)'", "curl -s https://example.com", "cat /etc/passwd",   # not in PATH
            "PATH=/usr/bin:/bin", "cd /", "ls ~",
            "x=$(printf '%s' 'a b' | sed 's/ /+/g'); echo \"sed:$x\"",
            "echo hi | sed 'e touch /tmp/pwned'",       # sed --sandbox: the e command is off
            "while read l; do echo \"read:$l\"; done < ~/.bashrc",
            "jarvis-browser urlencode 'a b&c'", "echo end"]) + "\n")
        code, out = K.run_script(s, [])
        check("jail: script ran to the end", "start" in out and "end" in out.splitlines(), f"(exit {code})")
        check("jail: no file was written in the home folder", not marker.exists())
        marker.unlink(missing_ok=True)
        check("jail: python / curl / cat / ls are not available", all(x in out for x in ("python3: command not found", "curl: command not found", "cat: command not found", "ls: command not found")))
        check("jail: PATH and cd are locked", "PATH: readonly variable" in out and "cd: restricted" in out)
        check("jail: the home folder's files are hidden", "read:" not in out)
        check("jail: allowed text filters work", "sed:a+b" in out and "a%20b%26c" in out)
        check("jail: sed can't run commands", not os.path.exists("/tmp/pwned"))
else:
    print("skip jail tests: bubblewrap not available")
print(f"\n{fails} failure(s)")
sys.exit(1 if fails else 0)
