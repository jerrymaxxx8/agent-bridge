<div align="center">

# agent-bridge

**这个 skill 让你从主会话把任务交给本机 Codex 或 Antigravity CLI，取回回复，还能在终端接手同一个子会话。**

[![Claude Code skill](https://img.shields.io/badge/Claude%20Code-skill-D97757)](#安装)
[![Codex skill](https://img.shields.io/badge/Codex-skill-1f2328)](#安装)
[![Antigravity skill](https://img.shields.io/badge/Antigravity-skill-4285F4)](#安装)
[![skill 正文：简体中文](https://img.shields.io/badge/skill%20text-%E7%AE%80%E4%BD%93%E4%B8%AD%E6%96%87-0969da)](#一览)
[![许可证：MIT](https://img.shields.io/badge/license-MIT-2da44e)](LICENSE)

[English](README.md) · **简体中文**

[一览](#一览) · [原生会话](#原生会话) · [权限](#权限) · [结果与恢复](#结果与恢复) · [安装](#安装) · [使用](#使用)

</div>

---

假设你在 Claude Code 里排查一个失败的测试，想听听另一个 Agent 的判断。可以让 Codex 查明原因，在 Claude Code 里看完回复，再让它多检查一个边界情况。追问会回到刚才的 Codex 会话，它可以接着上一次的排查结果继续分析。

在 Claude Code、Codex 和 Antigravity 里都能用 `bridge`。新开的子会话看不到主会话的对话记录，所以你要求派发任务时，主 Agent 会把目标、相关背景、约束和验收要求写进任务说明。拿到回复后，主 Agent 会核对结论和实际改动，再向你汇报。

[skill 正文](bridge/SKILL.md)使用简体中文。[Python 运行器](bridge/scripts/agent_bridge.py)只用标准库，直接调用本机已安装的 CLI。

## 一览

| | |
| :-- | :-- |
| **从哪里派发** | Claude Code、Codex 或 Antigravity（App 和 `agy` 命令行） |
| **交给谁** | 指定 `codex` 或 `agy`，也可以用 `both` 分别听取两边的意见 |
| **默认权限** | 默认只读，需要改文件时明确提出。两个 CLI 对只读的限制不同 |
| **返回什么** | 状态、回复、执行记录和告警。拿到会话 ID 后，还会给出终端接管命令 |
| **如何继续** | 用 `--resume` 在原生会话里追问，或在终端接管 |
| **本地数据** | `~/.agents/bridge/`，与 skill 安装目录和仓库分开存放 |

<p align="center"><img src="docs/bridge-flow_zh.svg" alt="主会话把任务和权限交给 bridge，由 Codex 或 agy 在原生子会话中执行。主会话核对回复和改动，你可以用会话 ID 追问，也可以在终端接管。" width="100%"></p>

## 原生会话

每次派发都会生成一个 **`run_id`**，用它查看进度或取消这次运行。**`session_id`** 标识原生会话。在同一个会话里追问，`run_id` 会变，`session_id` 保持不变。

下表列出运行器调用的原生命令，省略了部分参数。

| CLI | 新任务 | 通过 bridge 续接 | 在终端接管 |
| :-- | :-- | :-- | :-- |
| Codex | `codex exec --json …` | `codex exec resume … <id> -` | `codex resume <id>` |
| Antigravity | `agy --output-format stream-json --print=…` | `agy --conversation <id> --print=…` | `agy --conversation <id>` |

等运行结束后，再使用结果中 `take over:` 后面的命令。它已经包含切换工作目录的步骤。运行途中在别处打开同一个 `agy` 会话，可能会中断事件流。

在 Claude Code 里，运行器优先使用会话目录，找不到时回退到 Shell 当前目录。其他宿主使用当前工作目录。续接时，如果有本地记录且没有指定 `--cwd`，运行器会沿用记录中的目录。

运行器会先从子进程环境中移除 `CLAUDE_CODE_SESSION_ID`、`CLAUDE_PID`、`CLAUDE_PROJECT_DIR`、`CODEX_THREAD_ID` 和以 `ANTIGRAVITY_` 开头的变量，再应用你为相应 CLI 配置的环境变量。

## 权限

- **Codex** 默认使用 `sandbox_mode="read-only"`。加 `--write` 后，运行器请求 `workspace-write` 权限。需要在这个写入沙箱里联网时，再加 `--network`。
- **Antigravity CLI** 默认收到只读任务说明，并为本次会话添加一条禁止 `write_file(/)` 的规则。加 `--write` 后，运行器不再添加这两项限制，CLI 自身的权限规则仍然生效。

> [!WARNING]
> 非交互模式下的 `agy` 仍有可能通过 Shell 命令写文件。如果能取得 Git 快照，bridge 会对比只读任务前后的工作区，发现变化就告警。这项检查无法阻止写入，也无法发现所有变化或判断是谁做的改动。

想听取两份独立的审查意见，可以指定 `both`。主 Agent 会分别调用两个 CLI，再比较结论。若要并行修改文件，应使用各自独立的 worktree，并分别确认启动目录。

## 结果与恢复

如果运行器记录到了失败的命令，结果中的 `failed:` 会列出最近 10 条。即使回复看起来完整，也要检查状态和告警。外层 Codex 沙箱可能会限制子进程运行或联网。

- **`SUCCESS`** 表示 CLI 报告执行成功。仍需按任务要求核对实际改动。
- **`ERROR`、`DENIED`、`TIMEOUT`、`CANCELLED`** 分别表示出错、操作被拒、超时或收到停止请求。继续前先检查日志和可用的会话 ID。
- **`RECOVERED`** 表示运行器从 `agy` 本地会话库取回了回复。执行记录和改动列表只覆盖事件流中断前的部分。

按 UTF-8 字节计算，Claude Code 和 Codex 默认直接显示最多 **15,000 字节**的回复，其他调用方为 **7,500 字节**。超限时只展示开头最多 **1,500 字节**的预览，并给出完整 `response.md` 的路径。对已完成的运行，使用 `show` 加 `--max-print 0` 可以查看全文。

连续 **600 秒**没有收到 `agy` 事件时，运行器会以只读方式检查 `~/.gemini/antigravity-cli/conversations/<id>.db`。如果会话库进度领先于事件流，最后一步是没有工具调用的完整回复，且通过了 **120 秒**的稳定性检查，运行器就会停止卡住的进程并返回这条回复。注意查看告警中是否有其他客户端追加的消息。

运行卡住且还没有生成结果时，`show` 可以显示会话库里最新的回复。回复过长时，它会尝试把全文保存到本次运行目录下的 `stalled_reply.md`。如果是续接的会话，先确认这条回复回答的是本次问题。

### 本地数据与配置

只读任务也会产生日志。请将整个 `~/.agents/bridge/` 目录保留在仓库之外。如果设置 `AGENT_BRIDGE_HOME`，请使用仓库外的绝对路径。

| `~/.agents/bridge/` 下的文件或目录 | 内容 |
| :-- | :-- |
| `runs/<run_id>/` | `prompt.md` 保存完整任务，`response.md` 保存回复。另有 `meta.json`、`events.jsonl`、`stderr.log` 和 `result.json`。日志可能含有私人路径、命令和文件内容 |
| `config.json` | 可选配置，可以修改 CLI 路径、环境变量、参数、超时和输出上限 |
| `links.jsonl` | 拿到新会话 ID 后追加一条父子会话记录。续接会话时保留原来的关联 |

**可选集成**　AgentHub 可以把子会话折叠在 Claude Code、Codex 或 `agy` 的父会话下。运行器无法识别父会话时会记录 `"parent": null`，AgentHub 会在侧边栏隐藏这类子会话。

<details>
<summary>默认配置</summary>

```json
{
  "agents": {
    "codex": { "bin": "codex", "env": {}, "extra_args": [] },
    "agy": { "bin": "agy", "env": {}, "extra_args": [] }
  },
  "default_timeout": 3600,
  "max_print_bytes": { "claude": 15000, "codex": 15000, "default": 7500 },
  "preview_bytes": 1500,
  "allow_cwd_override": false,
  "stall_seconds": 600,
  "agy_home": "~/.gemini/antigravity-cli"
}
```

将 `stall_seconds` 设为 `0` 可以关闭会话库检查。请勿将密钥填入 `env` 或 `extra_args`。执行 `check` 会显示配置中的环境变量值，运行记录也会保存 CLI 参数。

</details>

## 安装

以下步骤使用 Unix Shell 和 Python 3（运行器可在 macOS 的 Python 3.9 下运行）。安装需要调用的 CLI（`codex`、`agy` 或两者），并确认可以在终端里正常使用。仓库只需克隆一次，各客户端读取同一个 [`bridge/`](bridge/) 文件夹。

| 客户端 | 怎么找到 skill |
| :-- | :-- |
| Claude Code | `~/.claude/skills/` 里的软链接 |
| Codex | `~/.agents/skills/` 里的软链接 |
| Antigravity（App 和 `agy` 命令行） | `~/.gemini/config/skills.json` 里的一条登记 |

> [!IMPORTANT]
> Antigravity 会跳过软链接形式的 skill 文件夹，请按下方示例在 `skills.json` 里登记仓库。

首次安装时运行以下命令。如果已有同名 skill 目录或链接，跳过对应的 `ln -s` 命令，先核实它指向哪里。

```sh
git clone https://github.com/jerrymaxxx8/agent-bridge.git ~/GitHub-Projects/agent-bridge
mkdir -p ~/.agents/skills ~/.claude/skills
ln -s ~/GitHub-Projects/agent-bridge/bridge ~/.agents/skills/bridge
ln -s ~/.agents/skills/bridge ~/.claude/skills/bridge
```

使用 Antigravity 时，新建 `~/.gemini/config/skills.json` 并填入以下内容。如果文件已存在，只把这一项追加到 `entries` 数组里，保留其他登记。

```json
{
  "entries": [
    { "path": "~/GitHub-Projects/agent-bridge", "include_only": ["bridge"] }
  ]
}
```

如果克隆到别处，同步调整软链接和登记中的仓库路径。即使只使用 Antigravity，也要保留 `~/.agents/skills/bridge` 这个入口，因为 skill 从这里调用脚本。已打开的 `agy` 会话可以用 `/skills reload` 重新加载。

## 使用

在 Claude Code 和 Antigravity 里输入 `/bridge`，在 Codex 里输入 `$bridge`。

```text
/bridge codex 查明这个测试失败的原因，不要修改文件。
/bridge agy --write 给空输入的情况补一个回归测试。
$bridge both 分别审查这个修复方案，比较两边的结论。
```

也可以直接说“让 codex 审查这次改动”，或在点名 Codex 和 agy 后说“两个都问问”。想继续追问时，等上一次运行结束，再让同一个 Agent 多检查一个边界情况。

### 在终端运行

在项目目录里检查 CLI 并派发任务。`check` 会同时检查两个 CLI，缺少任意一个都会返回非零退出码。已安装的那一个仍可单独使用。按命令名查找时，运行器先查 `PATH`，再依次查 `~/.local/bin`、`/opt/homebrew/bin` 和 `/usr/local/bin`。

```sh
B="$HOME/.agents/skills/bridge/scripts/agent_bridge.py"
python3 "$B" check
python3 "$B" run --agent codex --prompt "查明这个测试失败的原因，不要修改文件。"
python3 "$B" list -n 20
```

将下面的 `RUN_ID` 或 `SESSION_ID` 换成结果里的对应值。

```sh
python3 "$B" show RUN_ID
python3 "$B" run --resume SESSION_ID --prompt "输入为空时会发生什么？"
```

| 命令或参数 | 作用 |
| :-- | :-- |
| `run --agent codex` 或 `run --agent agy` | 每次启动一个 CLI。任务可从标准输入、`--prompt` 或 `--prompt-file PATH` 读取 |
| `run --resume SESSION_ID` | 续接原生会话。若本地没有匹配的运行记录，还需指定 `--agent` |
| `--write`、`--network` | `--write` 允许修改文件。`--network` 仅对 Codex 写入任务生效 |
| `--cwd DIR`、`--cwd-approved` | 指定启动目录。默认情况下，切换到其他目录需要加 `--cwd-approved`，仅在用户同意后使用 |
| `--add-dir DIR` | 添加额外目录，可重复传入。对 `agy` 和 Codex 写入任务生效 |
| `--model`、`--effort`、`-- <args>` | 指定模型、推理强度，或把可信参数透传给原生 CLI |
| `--timeout SEC`、`--max-print BYTES` | 覆盖默认 3,600 秒超时或正文显示上限。任一项设为 `0` 即取消对应限制 |
| `show RUN_ID` | 查看进度或结果。`--tail N` 显示最近的活动（默认 15 条），`--json` 输出已完成的结果 |
| `list -n N` | 列出最近的运行记录（默认 20 条） |
| `cancel RUN_ID` | 请求停止正在运行的任务。请使用完整的运行 ID |
| `check` | 查看 CLI 位置、版本、调用方、输出上限和相关路径 |

## 目录结构

```
bridge/SKILL.md                 任务派发和验收规则
bridge/scripts/agent_bridge.py  原生 CLI 运行器
docs/                           README 使用的中英文流程图
```

## 许可证

[MIT](LICENSE)
