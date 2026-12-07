# Auto Compact

在原会话中创建 Antigravity 原生检查点，无需新开对话。定期扫描可处理
达到 **400,000 token** 且完全空闲 **30 秒**的会话，包括安装前就已打开的会话。
使用量在 **150,000–399,999 token** 的会话需空闲 **15 分钟**。两档扫描都
跳过空闲超过 **60 分钟**的会话。若钩子可直接调用压缩，会话完全空闲且
达到 400,000 token 后，`Stop` 还会在 **3 秒**后复查。
用量取自日志中最新有效的 `input_tokens + cache_read_tokens`，与 `/context`
的精确用量不同。只有原会话日志出现新的、已完成的 `CHECKPOINT`，才会记为成功。

插件仅依赖 `agy` 和 **Python 3.9+** 标准库，需 POSIX 环境（如 Linux、macOS）。
无需 T3 Code、caveman-engine、systemd 或 launchd。目标客户端为
**Antigravity App 和 CLI**；IDE 尚未验证。请确认 App 能找到 `python3`，
其 PATH 可能与终端不同。

## 安装和预览

在包含插件目录的上一级，先预览候选会话，再安装：

~~~sh
python3 ./agy-auto-compact/scripts/auto_compact.py sweep --dry-run --verbose
agy plugin install ./agy-auto-compact
~~~

在 Antigravity 中调用 `/auto-compact`，可查看状态、预览候选会话、手动扫描
或调整阈值。也可在插件目录中直接运行：

~~~sh
python3 scripts/auto_compact.py status --json
python3 scripts/auto_compact.py sweep --conversation CID --bypass-idle
python3 scripts/auto_compact.py config --set minTokens=180000
~~~

`--bypass-idle` 只跳过空闲时长限制，不绕过完全空闲和安全检查。
若安装后仅需预览，请在安装前运行 `config --set enabled=false`；
仍可查看会话状态和预览扫描。`status --json` 用 `eligible (immediate)`
标记可立即压缩的高用量会话，最近的失败原因见历史记录的 `lastError`。

## App sidecar 与 CLI 通道

**Antigravity Hub 2.38 及以上**安装插件后会自动启动
`agy-auto-compact/idle-compact`，App 运行时每两分钟扫描一次。
如需禁用，请将以下条目合并到 `~/.gemini/config/config.json` 的
`sidecars` 中，保留已有配置。较旧版本若需手动启用，请改用 `true`。

~~~json
{
  "sidecars": {
    "agy-auto-compact/idle-compact": { "enabled": false }
  }
}
~~~

`auto` 模式下，App sidecar 通过已登录的 App Language Server 执行
`agentapi send-message --as-user CID /compact`。`--as-user` 仅限有权限的
sidecar。CLI 和已通过 ACP 登录的会话库使用 `agy acp --stdio`。
App 会话若没有 ACP 登录、又不在 sidecar 中，则会暂缓处理，不消耗重试次数。
若要通过 ACP 压缩 App 会话，可用 `agy acp --app-data-dir antigravity --login`
登录。

`Stop` 和 `SessionStart` 默认也可每两分钟触发一次扫描。仅使用 CLI 时，
没有新的钩子事件就需等待下次事件或手动扫描。

## 配置

优先级从高到低：CLI 参数、环境变量、配置文件、默认值。`config --show`
显示实际生效的配置，可重复使用 `config --set KEY=VALUE` 修改设置，
或用 `config --reset` 清除文件中的自定义值。除 `transport`、`agyBin` 和
`agentapiBin` 外，值均为 JSON。`sweep` 和 `status` 也支持
`--transport` 和 `--agentapi-bin`。

配置文件默认为 `~/.gemini/config/agy-auto-compact.json`，可用
`AGY_AUTO_COMPACT_CONFIG` 覆盖。状态目录默认为 `$XDG_STATE_HOME/agy-auto-compact`，
未设置该变量时使用 `~/.local/state/agy-auto-compact`。可用
`AGY_AUTO_COMPACT_STATE_DIR` 覆盖。App 和终端应使用相同的绝对路径，支持 `~`。
`status` 和 `--dry-run` 不创建或更新压缩状态。

| 配置项 | 默认值 | 用途 |
| --- | --- | --- |
| `enabled` | `true` | 是否执行压缩并允许钩子调度。 |
| `minTokens` | `150000` | 空闲扫描或手动压缩的最低估算用量。 |
| `immediateTokens` | `400000` | Stop 钩子和快速扫描的最低用量；`0` 禁用此档。 |
| `immediateGraceSec` | `30` | 高用量会话扫描前的空闲秒数，不超过 `minIdleSec`。 |
| `minIdleSec` / `maxIdleSec` | `900` / `3600` | 常规空闲下限及两档共用的上限（秒）；上限为 `0` 表示不限。 |
| `immediateDelaySec` | `3` | Stop 触发后等待多少秒再检查。 |
| `sweepIntervalSec` | `120` | 钩子扫描的最小间隔（秒）；`0` 禁用。 |
| `compactTimeoutSec` | `240` | ACP 请求或 App 提交并等待检查点的总超时（秒）。 |
| `maxCompactionsPerRun` | `3` | 每次扫描最多尝试压缩的会话数。 |
| `retryCooldownSec` | `900` | 同一会话版本的重试间隔（秒）。 |
| `maxRetriesPerGeneration` | `2` | 同一会话版本首次尝试后的重试次数。 |
| `claimTtlSec` | `360` | 中断任务的占用过期时间；至少覆盖压缩和验证所需时间。 |
| `appDataDirs` | `["auto"]` | 自动检测 App 和 CLI，也可指定 Gemini 目录下的直接子目录。 |
| `agyBin` | 空（自动） | 指定 AGY 可执行文件；默认搜索 PATH 和常见安装路径。 |
| `transport` | `auto` | 按会话库和运行环境选择；`agentapi` 要求 App sidecar，`acp` 强制使用 ACP。 |
| `agentapiBin` | 空（自动） | 指定可执行文件；默认搜索 PATH 和 App 会话库下的 `bin/agentapi`。 |

环境变量使用 `AGY_AUTO_COMPACT_` 加大写下划线配置名，例如
`AGY_AUTO_COMPACT_IMMEDIATE_GRACE_SEC=30` 或 `AGY_AUTO_COMPACT_TRANSPORT=auto`。
两个可执行文件对应 `AGY_BIN` 和 `AGY_AGENTAPI_BIN`。

### 哪些会话会被跳过

插件只读访问本地 SQLite 目录，要求会话日志的归属明确、工作区可访问。
若会话已归档、是子会话、仍在运行，或在提交请求前发生变化，就会跳过。
在只读文件系统上，缺少 WAL/SHM 辅助文件时也可能无法读取目录。
最后一次检查后，用户仍有可能提交新消息。启用无人值守前，请在可丢弃的
会话中确认客户端能安全处理并发消息，并能显示生成的检查点。

本插件参考 Vittorio Compagno 的
[antigravity-kit](https://github.com/vittoriocompagno/antigravity-kit)，
使用 MIT 许可证。
