---
name: auto-compact
description: Inspect Antigravity context usage, preview or run native checkpoint compaction, and configure idle thresholds or the optional App schedule.
---

Run the bundled script with Python 3.9 or newer. In an installed plugin it is at
`~/.gemini/config/plugins/agy-auto-compact/scripts/auto_compact.py`. From a
checkout, use `scripts/auto_compact.py`.

- Show detected stores, effective settings, candidates and recent results: `status` or `status --json`.
- Preview the next sweep without changing conversations or state: `sweep --dry-run --verbose`.
- When the user requests compaction, run `sweep` or `sweep --conversation CID --bypass-idle`.
  A targeted run still requires a fully idle, eligible conversation.
- Inspect settings with `config --show`. For a requested change, use
  `config --set minTokens=180000` with the requested key and value.
  `config --reset` restores file defaults; environment overrides still apply.
- To enable recurring checks while Antigravity App is running, tell the user to
  enable `agy-auto-compact/idle-compact`. Point them to the enablement snippet
  in the plugin README. Do not edit Antigravity's global config on their behalf.
