#!/usr/bin/env bash
# Runs every Jarvis check: syntax of all sources + the test suites. No AI calls, no changes to real state.
#   tests/run.sh
cd "$(dirname "$0")/.." || exit 1
fail=0
step() { printf '\n== %s\n' "$1"; }
step "syntax: python"
python3 -m py_compile $(git ls-files -co --exclude-standard '*.py') && echo ok || fail=1
step "syntax: javascript"
for f in $(git ls-files -co --exclude-standard '*.js' | grep -v node_modules | grep -v 'extension/config.js'); do node --check "$f" || fail=1; done; echo ok
step "syntax: shell"
for f in install.sh tests/run.sh reminders/pa-phone-notify brakes/githooks/_dispatch voice/jarvis-wake voice/jarvis-media orb/jarvis-orb; do bash -n "$f" || fail=1; done; echo ok
step "syntax: json"
for f in $(git ls-files -co --exclude-standard '*.json' | grep -v node_modules); do python3 -c "import json,sys; json.load(open(sys.argv[1]))" "$f" || { echo "bad json: $f"; fail=1; }; done; echo ok
if command -v ruff >/dev/null 2>&1; then step "lint: ruff"; ruff check -q . || fail=1; fi
if command -v shellcheck >/dev/null 2>&1; then step "lint: shellcheck"; shellcheck -S warning install.sh reminders/pa-phone-notify brakes/githooks/_dispatch voice/jarvis-wake voice/jarvis-media orb/jarvis-orb && echo ok || fail=1; fi
suite() {  # run one suite; show only failures and the summary line
  step "$2"
  out="$("$1" "$2" 2>&1)" || fail=1
  printf '%s\n' "$out" | grep -v '^ok ' | tail -25
}
for t in tests/test_brakes.py tests/test_plan_job.py tests/test_skill.py tests/test_misc.py tests/test_recheck.py; do suite python3 "$t"; done
suite node tests/test_js.js
printf '\n%s\n' "$([ $fail = 0 ] && echo 'ALL CHECKS PASSED' || echo 'SOMETHING FAILED (see above)')"
exit $fail
