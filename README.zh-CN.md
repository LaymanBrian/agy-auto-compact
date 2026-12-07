# Auto Compact

在原会话中创建 Antigravity 原生检查点，无需新开对话。对话完全空闲时，
`Stop` 钩子会检查上下文是否达到 **400,000 token**，并在 **3 秒**后复查。
常规扫描则处理达到 **150,000 token** 且已空闲 **15–60 分钟**的会话。
用量取自日志中最新有效的 `input_tokens + cache_read_tokens`，与 `/context`
的精确用量不同。只有原会话日志出现新的、已完成的 `CHECKPOINT`，才会记为成功。

插件仅依赖 `agy` 和 **Python 3.9+** 标准库，需 POSIX 环境（如 Linux、macOS）。
无需 T3 Code、caveman-engine、systemd 或 launchd。目标客户端为
**Antigravity App 和 CLI**；IDE 尚未验证。请确认 App 能找到 `python3`
和 `agy`，其 PATH 可能与终端不同。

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

`--bypass-idle` 只跳过空闲时长限制。只有 `Stop` 启动的延迟任务使用即时阈值。
若安装后仅需预览，请在安装前运行 `config --set enabled=false`；
仍可查看会话状态和预览扫描。

## 在 Antigravity App 中启用定期扫描

默认情况下，`Stop` 和 `SessionStart` 钩子最多每两分钟触发一次扫描。
如果没有新的钩子事件，其他会话即使已满足空闲条件，也不会立即被发现。
要在 **App 运行期间**定期扫描，请将以下 `agy-auto-compact/idle-compact`
条目合并到 `~/.gemini/config/config.json` 的 `sidecars` 中，保留已有配置：

~~~json
{
  "sidecars": {
    "agy-auto-compact/idle-compact": { "enabled": true }
  }
}
~~~

sidecar 使用 App 内置调度，每两分钟运行一次。`sweepIntervalSec` 只限制钩子
触发的扫描，不影响 sidecar 或手动扫描。

## 配置

优先级从高到低：CLI 参数、环境变量、配置文件、默认值。`config --show`
显示实际生效的配置，可重复使用 `config --set KEY=VALUE` 修改设置，
或用 `config --reset` 清除文件中的自定义值。除 `agyBin` 外，值均为 JSON。

配置文件默认为 `~/.gemini/config/agy-auto-compact.json`，可用
`AGY_AUTO_COMPACT_CONFIG` 覆盖。状态目录默认为 `$XDG_STATE_HOME/agy-auto-compact`，
未设置该变量时使用 `~/.local/state/agy-auto-compact`。可用
`AGY_AUTO_COMPACT_STATE_DIR` 覆盖。App 和终端应使用相同的绝对路径，支持 `~`。
`status` 和 `--dry-run` 不创建或更新压缩状态。

| 配置项 | 默认值 | 用途 |
| --- | --- | --- |
| `enabled` | `true` | 是否执行压缩并允许钩子调度。 |
| `minTokens` | `150000` | 空闲扫描或手动压缩的最低估算用量。 |
| `immediateTokens` | `400000` | Stop 钩子的最低用量；`0` 禁用即时压缩。 |
| `minIdleSec` / `maxIdleSec` | `900` / `3600` | 扫描的空闲时长范围（秒）；最大值为 `0` 表示无上限。 |
| `immediateDelaySec` | `3` | Stop 触发后等待多少秒再检查。 |
| `sweepIntervalSec` | `120` | 钩子扫描的最小间隔（秒）；`0` 禁用。 |
| `compactTimeoutSec` | `240` | ACP 请求的总超时（秒）。 |
| `maxCompactionsPerRun` | `3` | 每次扫描最多尝试压缩的会话数。 |
| `retryCooldownSec` | `900` | 同一会话版本的重试间隔（秒）。 |
| `maxRetriesPerGeneration` | `2` | 同一会话版本首次尝试后的重试次数。 |
| `claimTtlSec` | `360` | 中断任务的占用过期时间；至少覆盖 ACP 和验证所需时间。 |
| `appDataDirs` | `["auto"]` | 自动检测 App 和 CLI，也可指定 Gemini 目录下的直接子目录。 |
| `agyBin` | 空（自动） | 指定 AGY 可执行文件；默认搜索 PATH 和常见安装路径。 |

环境变量使用 `AGY_AUTO_COMPACT_` 加大写下划线配置名，例如
`AGY_AUTO_COMPACT_MIN_TOKENS=180000`；`agyBin` 对应 `AGY_BIN`。

### 哪些会话会被跳过

插件只读访问本地 SQLite 目录，要求会话日志的归属明确、工作区可访问。
若会话已归档、是子会话、仍在运行，或在提交请求前发生变化，就会跳过。
在只读文件系统上，缺少 WAL/SHM 辅助文件时也可能无法读取目录。
最后一次检查后，用户仍有可能提交新消息。启用无人值守前，请在可丢弃的
会话中确认客户端能安全处理并发消息，并能显示生成的检查点。尚未实测
App 调度和原生写入行为。

本插件参考 Vittorio Compagno 的
[antigravity-kit](https://github.com/vittoriocompagno/antigravity-kit)，
使用 MIT 许可证。
