# Auto Compact

Create native Antigravity checkpoints in the same conversation. Sweeps can
compact sessions at **400,000 tokens** after **30 seconds** of full idleness,
including sessions already open at install. Sessions from **150,000** to
**399,999 tokens** wait **15 minutes**. Neither tier sweeps sessions idle for
over **60 minutes**. Where the transport is available to hooks, a fully idle
`Stop` at 400,000 tokens also schedules a recheck after **3 seconds**.
Usage is the latest usable transcript
`input_tokens + cache_read_tokens` estimate, not the exact `/context` count.
A run succeeds only when a new completed `CHECKPOINT` appears in that conversation.

The plugin needs `agy` and **Python 3.9+** on POSIX (e.g. Linux or macOS). It uses
the standard library and requires no T3 Code, caveman-engine, systemd or launchd.
It targets **Antigravity App and CLI**; IDE support is unverified. Make sure
the App can find `python3`: its PATH can differ from your terminal's.

## Install and preview

From the directory containing the checkout, preview the current candidates
before installing:

~~~sh
python3 ./agy-auto-compact/scripts/auto_compact.py sweep --dry-run --verbose
agy plugin install ./agy-auto-compact
~~~

Invoke `/auto-compact` to check status, preview candidates, request a manual
sweep, or change a threshold. From the checkout you can also run:

~~~sh
python3 scripts/auto_compact.py status --json
python3 scripts/auto_compact.py sweep --conversation CID --bypass-idle
python3 scripts/auto_compact.py config --set minTokens=180000
~~~

`--bypass-idle` skips the idle-time window, not the fully-idle and safety checks.
For a preview-only setup, run `config --set enabled=false` before installing.
Status and dry runs still inspect the stores. In `status --json`, high-context
sessions ready to compact are labeled `eligible (immediate)`; recent failures
include `lastError` in the attempt history.

## App sidecar and CLI transport

**Antigravity Hub 2.38+** automatically starts the bundled
`agy-auto-compact/idle-compact` sidecar on install. It checks every two minutes
while the App is running. To disable it, merge this entry into `sidecars` in
`~/.gemini/config/config.json`, keeping other settings intact. On older builds
that need explicit enablement, use `true` instead.

~~~json
{
  "sidecars": {
    "agy-auto-compact/idle-compact": { "enabled": false }
  }
}
~~~

In `auto` mode, the App sidecar sends `agentapi send-message --as-user CID /compact`
through the App's authenticated Language Server. `--as-user` requires an
authorized sidecar. CLI stores and ACP-logged-in stores use `agy acp --stdio`.
Outside a sidecar, unauthenticated App conversations are deferred without
using a retry. To run App compaction through ACP deliberately, sign in with
`agy acp --app-data-dir antigravity --login`.

`Stop` and `SessionStart` can also trigger sweeps, at most every two minutes
by default. For CLI-only use, without another hook event a newly eligible
session waits until the next event or manual sweep.

## Settings

Precedence: CLI overrides, environment, config file, defaults. Use
`config --show` to see the effective settings, `config --set KEY=VALUE` to
change them (repeatable), or `config --reset` to clear file overrides. Values
are JSON except the text settings `transport`, `agyBin`, and `agentapiBin`.
`sweep` and `status` also accept `--transport` and `--agentapi-bin`.

Config defaults to `~/.gemini/config/agy-auto-compact.json`; override it with
`AGY_AUTO_COMPACT_CONFIG`. State lives in `$XDG_STATE_HOME/agy-auto-compact`
or `~/.local/state/agy-auto-compact`; override with `AGY_AUTO_COMPACT_STATE_DIR`.
Use the same absolute paths in the App and terminal; `~` is expanded.
`status` and `--dry-run` never create or update compaction state.

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | Allow compaction and hook scheduling. |
| `minTokens` | `150000` | Minimum estimated tokens for an idle or manual sweep. |
| `immediateTokens` | `400000` | Minimum for delayed Stop checks and faster sweeps; `0` disables that tier. |
| `immediateGraceSec` | `30` | Seconds of idleness before a high-context sweep; capped by `minIdleSec`. |
| `minIdleSec` / `maxIdleSec` | `900` / `3600` | Standard idle minimum and maximum for both tiers; maximum `0` removes the cap. |
| `immediateDelaySec` | `3` | Seconds before a Stop worker rechecks the session. |
| `sweepIntervalSec` | `120` | Minimum seconds between hook sweeps; `0` disables them. |
| `compactTimeoutSec` | `240` | ACP request deadline or total App dispatch and checkpoint wait, in seconds. |
| `maxCompactionsPerRun` | `3` | Maximum attempted compactions per sweep. |
| `retryCooldownSec` | `900` | Minimum seconds between retries at the same generation. |
| `maxRetriesPerGeneration` | `2` | Retries after the first attempt at that generation. |
| `claimTtlSec` | `360` | Stale claim lifetime; at least the compaction and verification budget. |
| `appDataDirs` | `["auto"]` | Discover App and CLI catalogs, or list direct children of the Gemini directory. |
| `agyBin` | empty (auto) | AGY executable override. Otherwise search PATH and standard install locations. |
| `transport` | `auto` | Select by store and runtime; `agentapi` requires an App sidecar, `acp` forces ACP. |
| `agentapiBin` | empty (auto) | Executable override. Otherwise search PATH and the App store's `bin/agentapi`. |

Environment setting names use `AGY_AUTO_COMPACT_` plus the uppercase snake-case
key, e.g. `AGY_AUTO_COMPACT_IMMEDIATE_GRACE_SEC=30` or
`AGY_AUTO_COMPACT_TRANSPORT=auto`. Use `AGY_BIN` and `AGY_AGENTAPI_BIN`
for the respective executables.

### When compaction is skipped

Auto Compact reads local SQLite catalogs in read-only mode and needs an unambiguous
transcript owner and a readable local workspace. It skips archived, nested,
busy or changed sessions. A WAL catalog can be unavailable on a read-only
filesystem if its WAL/SHM side files are missing. A foreground client can still
accept a prompt after the final check. Before relying on unattended compaction,
use a disposable conversation to verify that the host handles concurrent user
input safely and that the foreground view picks up the checkpoint.

Inspired by [antigravity-kit](https://github.com/vittoriocompagno/antigravity-kit)
by Vittorio Compagno. Distributed under the MIT license.
