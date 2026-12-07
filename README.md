# Auto Compact

Create native Antigravity checkpoints in the same conversation. After a fully
idle turn, the `Stop` hook checks for **400,000 tokens** and schedules a recheck
**3 seconds** later. Regular sweeps check for **150,000 tokens** in conversations
that have been idle **15–60 minutes**. Usage is the latest usable transcript
`input_tokens + cache_read_tokens` estimate, not the exact `/context` count.
A run succeeds only when a new completed `CHECKPOINT` appears in that conversation.

The plugin needs `agy` and **Python 3.9+** on POSIX (e.g. Linux or macOS). It uses
the standard library and requires no T3 Code, caveman-engine, systemd or launchd.
It targets **Antigravity App and CLI**; IDE support is unverified. Check that
the App can find `python3` and `agy`; its PATH can differ from your terminal's.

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

`--bypass-idle` skips only the idle-time window. The immediate threshold applies
only to `Stop` workers. For a preview-only setup, run `config --set enabled=false`
before installing. Status and dry runs still inspect the stores.

## Enable periodic idle checks in Antigravity App

By default, `Stop` and `SessionStart` can trigger a sweep at most once every
two minutes. Without a new hook event, a conversation that becomes idle won't
be checked until the next event or manual sweep. For periodic checks while the
**App is running**, enable `agy-auto-compact/idle-compact` by merging this entry
into `sidecars` in `~/.gemini/config/config.json`. Keep other settings intact.

~~~json
{
  "sidecars": {
    "agy-auto-compact/idle-compact": { "enabled": true }
  }
}
~~~

The sidecar runs every two minutes using the App's built-in schedule.
`sweepIntervalSec` throttles hook sweeps, not this schedule or manual sweeps.

## Settings

Precedence: CLI overrides, environment, config file, defaults. Use
`config --show` to see the effective settings, `config --set KEY=VALUE` to
change them (repeatable), or `config --reset` to clear file overrides. Values
are JSON except `agyBin`.

Config defaults to `~/.gemini/config/agy-auto-compact.json`; override it with
`AGY_AUTO_COMPACT_CONFIG`. State lives in `$XDG_STATE_HOME/agy-auto-compact`
or `~/.local/state/agy-auto-compact`; override with `AGY_AUTO_COMPACT_STATE_DIR`.
Use the same absolute paths in the App and terminal; `~` is expanded.
`status` and `--dry-run` never create or update compaction state.

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | Allow compaction and hook scheduling. |
| `minTokens` | `150000` | Minimum estimated tokens for an idle or manual sweep. |
| `immediateTokens` | `400000` | Minimum for the delayed Stop check; `0` disables it. |
| `minIdleSec` / `maxIdleSec` | `900` / `3600` | Idle window in seconds; maximum `0` removes the upper limit. |
| `immediateDelaySec` | `3` | Seconds before a Stop worker rechecks the session. |
| `sweepIntervalSec` | `120` | Minimum seconds between hook sweeps; `0` disables them. |
| `compactTimeoutSec` | `240` | Total ACP request deadline in seconds. |
| `maxCompactionsPerRun` | `3` | Maximum attempted compactions per sweep. |
| `retryCooldownSec` | `900` | Minimum seconds between retries at the same generation. |
| `maxRetriesPerGeneration` | `2` | Retries after the first attempt at that generation. |
| `claimTtlSec` | `360` | Stale claim lifetime; at least the ACP and verification budget. |
| `appDataDirs` | `["auto"]` | Discover App and CLI catalogs, or list direct children of the Gemini directory. |
| `agyBin` | empty (auto) | AGY executable override. Otherwise search PATH and standard install locations. |

Environment setting names use `AGY_AUTO_COMPACT_` plus the uppercase snake-case
key, e.g. `AGY_AUTO_COMPACT_MIN_TOKENS=180000`. Use `AGY_BIN` for `agyBin`.

### When compaction is skipped

Auto Compact reads local SQLite catalogs in read-only mode and needs an unambiguous
transcript owner and a readable local workspace. It skips archived, nested,
busy or changed sessions. A WAL catalog can be unavailable on a read-only
filesystem if its WAL/SHM side files are missing. A foreground client can still
accept a prompt after the final check. Before relying on unattended compaction,
use a disposable conversation to verify that the host handles concurrent user
input safely and that the foreground view picks up the checkpoint. Live App
scheduling and native write behavior have not been verified here.

Inspired by [antigravity-kit](https://github.com/vittoriocompagno/antigravity-kit)
by Vittorio Compagno. Distributed under the MIT license.
