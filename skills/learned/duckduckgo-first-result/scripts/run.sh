#!/usr/bin/env bash
# Search DuckDuckGo and report the first result (title + address), then close the tab it opened.
set -u
if [ $# -lt 1 ]; then echo "usage: duckduckgo-first-result \"<search query>\""; exit 2; fi
query="$*"
enc=$(jarvis-browser urlencode "$query")
jarvis-browser open "https://html.duckduckgo.com/html/?q=${enc}" --new
sleep 2
page=$(jarvis-browser page --text 200)
jarvis-browser close
# result links are the numbered "link" items that are not DuckDuckGo's own: title, then the site address
results=$(printf '%s\n' "$page" | grep -E '^ +[0-9]+ link ' | grep -vi 'duckduckgo' | sed -E 's/^ +[0-9]+ link +//')
title=$(printf '%s\n' "$results" | sed -n 1p)
site=$(printf '%s\n' "$results" | sed -n 2p)
# CHECK: a real result has a title and a site address (the page echoing the query back is not proof)
if [ -z "$title" ] || ! printf '%s' "$site" | grep -Eq '^[a-z0-9.-]+\.[a-z]{2,}'; then
  echo "CHECK FAILED: no search result found on the DuckDuckGo page for '$query'"
  exit 3
fi
echo "First result for '$query': $title — $site"
