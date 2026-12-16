<div align="center">

# agent-bridge

**An agent skill that sends a task to your local Codex or Antigravity CLI, brings the reply back, and lets you pick up the same session in your terminal.**

[![Claude Code skill](https://img.shields.io/badge/Claude%20Code-skill-D97757)](#install)
[![Codex skill](https://img.shields.io/badge/Codex-skill-1f2328)](#install)
[![Antigravity skill](https://img.shields.io/badge/Antigravity-skill-4285F4)](#install)
[![Skill text: Simplified Chinese](https://img.shields.io/badge/skill%20text-%E7%AE%80%E4%BD%93%E4%B8%AD%E6%96%87-0969da)](#at-a-glance)
[![License: MIT](https://img.shields.io/badge/license-MIT-2da44e)](LICENSE)

**English** · [简体中文](README_zh.md)

[At a glance](#at-a-glance) · [Native sessions](#native-sessions) · [Permissions](#permissions) · [Results and recovery](#results-and-recovery) · [Install](#install) · [Usage](#usage)

</div>

---

Suppose you are investigating a failing test in Claude Code and want a second opinion. Ask Codex to trace the failure, read its answer in Claude Code, then ask it to check one more case. The follow-up goes back to the same Codex conversation, so you can build on the first investigation.

`bridge` works from Claude Code, Codex and Antigravity. When you ask it to delegate, the main agent writes a brief with the goal, relevant context, constraints and checks. The new session cannot see your main conversation. The main agent reviews the reply and checks any changes before reporting back.

The [skill text](bridge/SKILL.md) is in Simplified Chinese. The [Python runner](bridge/scripts/agent_bridge.py) uses only the standard library and calls the CLIs you already have installed.

## At a glance

| | |
| :-- | :-- |
| **From** | Claude Code, Codex, or Antigravity (app or `agy` CLI) |
| **To** | `codex`, `agy`, or `both` for two independent answers |
| **Default** | Read-only task. Ask for edits explicitly. The two CLIs enforce different limits |
| **Result** | Status, reply, activity, warnings, and a terminal command when the session ID is available |
| **Follow-up** | Continue the same native session with `--resume`, or take it over in your terminal |
| **Local data** | `~/.agents/bridge/`, separate from the installed skill and the repository |

<p align="center"><img src="docs/bridge-flow.svg" alt="The main agent gives bridge a task and permissions. Codex or agy runs it in a native session. The main agent checks the reply and changes. You can follow up with the session ID or take over in a terminal." width="100%"></p>

## Native sessions

Each dispatch gets a **`run_id`**. Use it to check progress or cancel that run. A **`session_id`** identifies the native conversation. A follow-up gets a new run ID and keeps the same session ID.

The runner uses these native commands, shown here with some options omitted.

| CLI | Start | Continue through bridge | Take over in a terminal |
| :-- | :-- | :-- | :-- |
| Codex | `codex exec --json …` | `codex exec resume … <id> -` | `codex resume <id>` |
| Antigravity | `agy --output-format stream-json --print=…` | `agy --conversation <id> --print=…` | `agy --conversation <id>` |

Wait for the run to finish, then use the `take over:` line in the result. It includes the working directory. Opening the same `agy` session elsewhere during a run can interrupt the event stream.

In Claude Code, the runner looks for the session directory and falls back to the shell's current directory. Other hosts use the current working directory. A follow-up reuses the recorded directory when available, unless you specify `--cwd`.

Before applying your CLI's environment settings, the runner removes `CLAUDE_CODE_SESSION_ID`, `CLAUDE_PID`, `CLAUDE_PROJECT_DIR`, `CODEX_THREAD_ID` and variables beginning with `ANTIGRAVITY_` from the child environment.

## Permissions

- **Codex** runs with `sandbox_mode="read-only"` by default. With `--write`, the runner requests `workspace-write`. Add `--network` to allow network access in that write sandbox.
- **Antigravity CLI** gets a read-only instruction and a session-only deny rule for `write_file(/)`. With `--write`, the runner omits both. The CLI's own permissions still apply.

> [!WARNING]
> Headless `agy` can still write through shell commands. When Git snapshots are available, bridge warns if the working tree changed during a read-only run. That check cannot prevent writes, detect every change or tell who made it.

For two independent reviews, ask for `both`. The skill runs each CLI separately and compares the answers. For parallel edits, use separate worktrees and approve the working directory for each run.

## Results and recovery

If the runner recorded failed commands, the `failed:` section lists the last ten. Check the status and warnings even when the reply looks complete. An outer Codex sandbox can block the child CLI or its network access.

- **`SUCCESS`** means the CLI reported success. Verify any changes against the task.
- **`ERROR`, `DENIED`, `TIMEOUT`, `CANCELLED`** indicate a failure, a refused action, a timeout or a stop request. Check the logs and any session ID before continuing.
- **`RECOVERED`** means the runner retrieved a reply from the local `agy` conversation store. Activity and edits cover only the part that streamed back.

The default inline reply limit is **15,000 UTF-8 bytes** for Claude Code and Codex, **7,500** for other callers. Longer replies get a preview of up to **1,500 bytes** and the path to the full `response.md`. Use `show` with `--max-print 0` to read a completed reply in full.

After **600 seconds** without an event from `agy`, the runner checks `~/.gemini/antigravity-cli/conversations/<id>.db` in read-only mode. If the store has advanced beyond the stream and its last step is a finished reply without tool calls, the runner checks for **120 seconds** of stability before stopping the stalled process and returning that reply. Review any warnings about messages from another client.

For a stalled run without a result, `show` can display the latest reply in the store and save a long one as `stalled_reply.md` in the run directory. On a resumed session, check that the reply answers your latest question.

### Local data and configuration

Read-only tasks also produce logs. Keep the entire `~/.agents/bridge/` directory outside the repository. If you set `AGENT_BRIDGE_HOME`, choose an absolute path outside your checkout.

| Under `~/.agents/bridge/` | Contents |
| :-- | :-- |
| `runs/<run_id>/` | Full task in `prompt.md`, reply in `response.md`, plus `meta.json`, `events.jsonl`, `stderr.log` and `result.json`. Logs can include private paths, commands and file contents |
| `config.json` | Optional overrides for CLI paths, environment, arguments, timeouts and output limits |
| `links.jsonl` | One parent–child record when a new session ID is received. Continuing a session keeps its original link |

**Optional integration.** AgentHub can group a child under its Claude Code, Codex or `agy` parent session. When the runner cannot identify a parent, it records `"parent": null` and AgentHub hides the child in its sidebar.

<details>
<summary>Default configuration</summary>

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

Set `stall_seconds` to `0` to disable the store check. Keep secrets out of `env` and `extra_args`. The `check` command prints configured environment values, and run metadata includes CLI arguments.

</details>

## Install

These instructions use a Unix shell and Python 3 (the runner works with macOS Python 3.9). Install the CLI you want to call (`codex`, `agy`, or both) and make sure you can use it in your terminal. Clone this repository once. Each client reads the same [`bridge/`](bridge/) folder.

| Client | How it finds the skill |
| :-- | :-- |
| Claude Code | A symbolic link in `~/.claude/skills/` |
| Codex | A symbolic link in `~/.agents/skills/` |
| Antigravity (app and `agy` CLI) | An entry in `~/.gemini/config/skills.json` |

> [!IMPORTANT]
> Antigravity skips skill folders that are symbolic links. Register the repository in `skills.json` as shown below.

For a fresh install, run these commands. If a skill directory or link already exists, skip its `ln -s` command and check where it points.

```sh
git clone https://github.com/jerrymaxxx8/agent-bridge.git ~/GitHub-Projects/agent-bridge
mkdir -p ~/.agents/skills ~/.claude/skills
ln -s ~/GitHub-Projects/agent-bridge/bridge ~/.agents/skills/bridge
ln -s ~/.agents/skills/bridge ~/.claude/skills/bridge
```

For Antigravity, create `~/.gemini/config/skills.json` with the following content. If it exists, append just the object to its `entries` array and keep the other entries.

```json
{
  "entries": [
    { "path": "~/GitHub-Projects/agent-bridge", "include_only": ["bridge"] }
  ]
}
```

If you clone elsewhere, adjust the repository path in the link and the manifest. Keep the `~/.agents/skills/bridge` entry even if you use only Antigravity, as the skill calls the script through that path. In an open `agy` session, run `/skills reload`.

## Usage

In Claude Code or Antigravity, type `/bridge`. In Codex, use `$bridge`.

```text
/bridge codex Trace the failing test and explain the cause without editing files.
/bridge agy --write Add a regression test for the empty input case.
$bridge both Review the proposed fix independently and compare the findings.
```

You can also say “Ask Codex to review this change” or, once you have named Codex and agy, “Ask both.” To follow up, wait for the run to finish and ask the same agent to check one more case.

### Run from a terminal

From your project directory, check the CLIs and send a task. The check looks for both CLIs and returns a nonzero exit code if either is missing. You can still run the one you have. For a command name, the runner searches `PATH` first, then `~/.local/bin`, `/opt/homebrew/bin` and `/usr/local/bin`.

```sh
B="$HOME/.agents/skills/bridge/scripts/agent_bridge.py"
python3 "$B" check
python3 "$B" run --agent codex --prompt "Trace the failing test without editing files."
python3 "$B" list -n 20
```

Replace `RUN_ID` or `SESSION_ID` with the corresponding value in the result.

```sh
python3 "$B" show RUN_ID
python3 "$B" run --resume SESSION_ID --prompt "What happens with empty input?"
```

| Command or option | What it does |
| :-- | :-- |
| `run --agent codex` or `run --agent agy` | Start one CLI. Supply the task on stdin, with `--prompt`, or with `--prompt-file PATH` |
| `run --resume SESSION_ID` | Continue a native session. Include `--agent` if bridge has no matching local record |
| `--write`, `--network` | Allow edits with `--write`. The `--network` flag applies only to Codex write runs |
| `--cwd DIR`, `--cwd-approved` | Set the start directory. By default, switching directories requires `--cwd-approved`. Use it only with the user's approval |
| `--add-dir DIR` | Repeat for extra directories. Applies to `agy` and to Codex write runs |
| `--model`, `--effort`, `-- <args>` | Override the model or reasoning effort, or pass trusted arguments through to the CLI |
| `--timeout SEC`, `--max-print BYTES` | Override the 3,600-second timeout or the inline reply limit. Set either to `0` to remove that limit |
| `show RUN_ID` | See live progress or a result. `--tail N` shows recent activity (default 15). `--json` prints a completed result |
| `list -n N` | List recent runs (default 20) |
| `cancel RUN_ID` | Request that an active run stop. Use the full run ID |
| `check` | Show CLI locations, versions, caller, output limits and paths |

## Layout

```
bridge/SKILL.md                 delegation and review instructions
bridge/scripts/agent_bridge.py  native CLI runner
docs/                           English and Chinese diagrams for this README
```

## License

[MIT](LICENSE)
