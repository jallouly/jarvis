---
name: jarvis-duckduckgo-first-result
description: Use when the owner asks to search DuckDuckGo for something and report the first result; it opens a new tab, prints the first result (title and site), then closes that tab. Learned by Jarvis from a real task; replays with no AI.
---

# duckduckgo-first-result (Jarvis muscle memory)

Run it — don't redo the task by hand:

```
jarvis-skill run duckduckgo-first-result "Betaflight 4.6 release notes"
```

Parameters:
- `$1`: search query, e.g. "Betaflight 4.6 release notes"

- Exit 0 = done (it prints what it did). Exit 3 = its check failed (the site/app changed): do the task the normal way
  (hands job / jarvis-browser), then `jarvis-skill learn <that job>` to refresh this recipe.
- Learned 2026-11-16 from job `1116-183337-ddg-search`: In a new Brave tab, search DuckDuckGo (https://html.duckduckgo.com/html/) for: Betaflight 4.6 release notes. Tell me the title of the first result, then close the tab you opened.
