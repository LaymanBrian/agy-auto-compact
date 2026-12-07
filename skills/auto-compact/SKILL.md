---
name: auto-compact
description: Inspect Antigravity context usage, preview or run native checkpoint compaction, and configure thresholds or the App sidecar.
---

Run the bundled script with Python 3.9 or newer. In an installed plugin it is at
`~/.gemini/config/plugins/agy-auto-compact/scripts/auto_compact.py`. From a
checkout, use `scripts/auto_compact.py`.

- Show detected stores, effective settings, candidates and recent results: `status` or `status --json`.
- Preview the next sweep without changing conversations or state: `sweep --dry-run --verbose`.
- Sweeps catch conversations at or above `immediateTokens` after `immediateGraceSec`
  (30 seconds by default). Other eligible conversations use the regular idle window.
- When the user requests compaction, run `sweep` or `sweep --conversation CID --bypass-idle`.
  A targeted run still requires a fully idle, eligible conversation.
- Inspect settings with `config --show`. For a requested change, use
  `config --set minTokens=180000` with the requested key and value.
  `config --reset` restores file defaults; environment overrides still apply.
- In `transport=auto`, the App sidecar uses `agentapi send-message --as-user`;
  CLI and ACP-logged-in stores use `agy acp --stdio`. App sessions without an
  ACP login are deferred to the sidecar. Leave `agentapiBin` on auto unless the
  user needs to specify the sidecar executable.
- Hub 2.38+ starts `agy-auto-compact/idle-compact` on install. To disable it
  or enable it on an older build, point the user to the README's global config
  example. Do not edit Antigravity's global config on their behalf.
