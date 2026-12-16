---
name: bridge
description: 把任务派给本机 codex / agy CLI 当子 Agent 并取回回复，每次生成可原生恢复的会话。用于：用户明确点名让 codex 或 agy 做事、修 bug、实现、审查、查资料、跑实验、搭笔记架构、要第二意见/盲评，或敲 /bridge，或继续之前的 codex / agy 会话。凡涉及调用本机 codex / agy CLI，必须通过本技能脚本执行，禁止绕过脚本直接裸跑 CLI。
argument-hint: "<codex|agy|both> [--write] [--resume <session_id>] <任务描述>"
---

# 派任务给 codex / agy

运行器调用原生 CLI 的非交互入口（`codex exec` / `agy --print`），每次派发都是真实会话：你可 `--resume` 追问，用户可用输出里的 `take over:` 命令在终端接管。

## 触发与委派原则

- **保守触发**：用户未提 `codex` / `agy` 且未敲 `/bridge` 时，绝不主动派活。
- **不猜对象**：按用户明确指定的 `codex` / `agy` / `both` 派发；若触发 `/bridge` 或要求派活却未写明对象，先用一句话确认“交给 `codex` 还是 `agy`（或 `both`）？”。
- **同任务闭环续派**：刚委派出去且尚未验收收尾的同一小任务，用户提出返工、修报错、微调或追问时，直接 `--resume <session_id>` 交回同一子会话；一旦任务收尾或用户转向新需求，自动回归主会话。
- **用户开启协作但未细说具体分工时的默认边界**（如“用 `codex` / `agy` 帮我们协作/完成这个任务”，仅用户明确提出时适用）：
  - **主会话负责（统筹与充分监督）**：意图理解、顶层计划与任务拆解、全局统筹、严格验收与监督（亲自核对 `git diff` / 关键指标与测试、把关方向和质量、做归因分析）、面向用户的通俗讲解与可视化交互，以及 ≤ 1 文件 / ~20 行极小改动、轻量收尾（如 `git push` / 发布 / 删除）和轻问答。
  - **指定助手负责（重体力活与独立挑刺）**：① 大范围侦察/查文献/深查源码（只读）；② 给主会话的计划/实验设计/代码做对抗性挑刺、独立 Review 或盲评（只读）；③ 大段编码/多文件重构/可运行 demo 与练习脚手架（`--write`）；④ 修复杂报错/调环境/跑对比与消融实验（`--write`）；⑤ 长篇实验 `.md` 报告/笔记骨架/批量处理（`--write`）。

## 1. 写任务说明（最关键）

子 agent 冷启动，看不到本对话和你读过的文件。像给新同事写工单：

```
目标：<一句话说清要什么结果，用目标句开头>
背景：<相关文件路径、你已确认的事实、已排除的方向、报错原文>
范围/约束：<能改哪些文件、不许动什么；不要 git commit/push；不要装依赖（除非需要）>
验收：<怎样算完成：哪个测试要过、要复现/验证什么>
回报：最后简短列出：做了什么、改了哪些文件、如何验证的、还有什么没解决或不确定
```

- 用户原话的要求原样带过去，不丢细节，也不替用户加需求；你已掌握的上下文（文件位置、根因线索）写进去。
- **控详略、按需落盘**：按任务轻重在工单“回报”栏约定详略——常规调研、摸底或核查类任务要求结论先行、精炼列出关键依据与风险，不在项目里新建多余文件；真正需要留档的重型实验或长分析，指定项目内输出文件路径，文字回复只留精炼摘要。
- 不要以 `/` 开头（agy 会当成斜杠命令）。

## 2. 派发

```bash
python3 ~/.agents/skills/bridge/scripts/agent_bridge.py run --agent codex <<'EOF'
<任务说明>
EOF
```

**启动目录**在 `cc` 下自动锁定当前 Claude Code 会话目录，在 `anti` / `agy` / `codex` 下为当前工作区目录，用户要在这里找到会话：

- **禁止调用脚本前先 `cd` 到其他目录**，也不要传指向别处的 `--cwd`。处理别处文件：任务里写绝对路径，并加 `--add-dir <目录>`；相对路径按当前项目目录写。
- 仅当用户明确指定启动目录，或用户同意为并行写任务开 worktree 时，才用 `--cwd <目录> --cwd-approved`。
- `--resume` 沿用原会话目录，开错目录不能靠它纠正：先 `cancel`，再不带 `--cwd` 新开。

其他参数：`--write` 允许改文件（默认只读）；`--resume ID`（可省 `--agent`）；`--model` / `--effort` 仅用户指定时传；`--add-dir DIR` 可重复；`--network` 仅 codex `--write` 时让沙箱联网；`--timeout SEC` 默认 `3600`（不要随便压短，避免深度推理调研半路超时；`0` 不限）；`--max-print BYTES` 覆盖本次正文直出字节上限（`0` 不限）；`-- <args>` 原样透传给原生 CLI。

- 只有任务需要改文件、且用户本意就是改东西才加 `--write`；审查、调查、问答一律只读。codex 只读是系统级沙箱；agy 只读不可靠，出现 `WARNING` 要告诉用户。
- 子 agent 在后台无交互运行，无法中途请示且受沙箱/权限限制；涉及删除文件、`git push` / 远端发布等需用户确认的收尾动作，留在主会话直接处理，不派给子 agent。
- 除非用户明确要求，不透传 `--dangerously-bypass-approvals-and-sandbox`、`--dangerously-skip-permissions` 等绕过沙箱/权限的参数。
- 预计超过 1–2 分钟的任务（大多数编码与深度调研任务）用异步后台运行（`cc` 用 Bash `run_in_background: true`，`anti` 自动后台等待完成通知），不要轮询；用户问进度时 `show <run_id>`。
- agy 卡住：run 进行中若有人用 `agy --conversation <id>` 打开同一会话，headless 进程会停止输出但不退出；运行器静默超时后会读 agy 会话库，拿到稳定的最终回复就以 `RECOVERED` 结束。用户说 agy 已做完或你怀疑卡住时，立刻 `show <run_id>`（别只看 runner 是否退出）并按其提示处理。run 未结束时给用户 `take over` 命令，要说明等 run 结束再接管。

## 3. 追问 / 继续

同一件事的追问、改进、接着做：`run --resume <session_id>`，只写增量指令；无关的新任务开新会话。不要对同一 session 同时发两次 `--resume`。

## 4. 多 agent 并行

- `both` / “两个都问问”：同一份任务说明分别派给 codex 和 agy，两个 Bash 调用放在同一条消息里、都后台运行；都返回后对比异同，给出你自己的判断和理由，不要只贴两份回复。
- 只读任务可随意并行。并行 `--write` 不能共用目录：先征得用户同意，用 `git worktree add` 各建目录，以 `--cwd <worktree> --cwd-approved` 派发，用户同意后再合并。

## 5. 处理结果

`status` 为 `SUCCESS` / `RECOVERED` / `ERROR` / `TIMEOUT` / `CANCELLED` / `DENIED`；其余字段自带标签，`--- response ---` 之后是最终回复或预览。

- **子 agent 的话是待验证的线索，不是事实。** 它改了代码：看 `git diff`，跑相关测试或复现；它新写了关键文件、重要报告或核心结果：打开认真读一读（新建文件不在 `git diff` 里），真正理解后再给出你的判断与建议，不要只照搬摘要。若核对发现明显问题或未达标，先如实汇报并问用户是否 `--resume` 返工。
- 若回执显示 `preview only`（超长预览）且需要完整内容，去读 `response.md`；若有 `failed:` 失败命令列表，核查原因后再做判断。
- **如实转述**失败、超时、被拒，附原因和日志路径；分清它做的和你验证/补充的，不把它的工作说成你的。
- 回复用户时始终附上 `take over` 命令。
- `DENIED`：headless 无法弹权限确认而被自动拒绝。把被拒动作告诉用户，问是否换目录、加权限或改用 `--write`。
- `ERROR`：看 `error` 和 `stderr tail`，需要时读日志目录里的 `events.jsonl` / `stderr.log`；若出现 `outer Codex sandbox` 警告，提醒用户为本次调用放行外层沙箱/联网权限。
- `RECOVERED`：`activity` / `edits` 只覆盖断流前，产物要自己逐项核对；`WARNING` 里其他客户端发来的用户消息要读，并告诉用户。
- `TIMEOUT`：会话完好，可 `--resume` 继续；带 stall `WARNING` 时用 `show` 或接管命令看那边状态。

## 6. 其他命令

```bash
B=~/.agents/skills/bridge/scripts/agent_bridge.py
python3 "$B" show <run_id|session_id>   # 完整结果；运行中为实时进度
python3 "$B" list -n 20                 # 最近派发
python3 "$B" cancel <run_id>            # 终止（会话保留，可 resume）
python3 "$B" check                      # 检查 codex / agy 及当前调用方自动字节阈值
```

日志：`~/.agents/bridge/runs/<run_id>/`；配置：`~/.agents/bridge/config.json`（CLI 路径、环境变量、默认参数、超时、分端 `max_print_bytes` / `preview_bytes`）。
