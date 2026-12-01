---
name: cockpit-dispatch
description: >-
  主代理按 Cockpit 规则查路由、派单、续接及验收时使用；被派出子代理与 Swarm Worker 禁激活。
---

# Cockpit 派发与交接

## 路由

直做/自验边界、角色、接管开关与红线见 [常驻规则](../../rules/AGENTS.md)。日常自动派单选三角色：未知位置、摸底或排查分析取证首轮直接派 `scout`（单一明确起点派 1 席，有 2 个及以上独立方向时同回合并发多路）；前端/UI 页面交互、视觉与文案按任务性质选 `standard`（不因纯样式改多文件转派 `deep`）；后端/复杂前端状态与跨模块数据流/高危/常规工程实现与排错修复选 `deep`。`expert` 与 `panel` 仅在用户明确要求时派出。

- 每次派单前查本地 `resolve.py`，无需 Sidecar 端口。同批同角色同参数并发共用一次查询，原席续接不重查；新批次、换参数（尤其 `--read-only`）或设置变更时重查。`--all` 看 5 角色与 `reason`（不含 `--read-only`，不得拿其返回的默认可写 `expert` 做只读复核）；`--read-only` 只配单角色，首选与兜底（含显式 Swarm）均只读；内置统一 `self`。降级报 `warning`，不套默认路由。若当前宿主无解析出的内置/Swarm 通道，改用可用授权备选或如实说明，不静默升档。
- `--role panel` 默认独立盲审（`--blind` 兼容保留；仅用户明确要求同板互看讨论时加 `--no-blind`）。盲审时，单席 Swarm 独立执行（`swarm_execution="single"`）；多席 Swarm 按 `order` 串行（`"serial"`），逐席 add → 收取该席结论 → kill，确认回收才开下一席，不传前席结果，避免共享板串扰。盲审降级到 Swarm 也遵守该隔离规则。无席则 `blind_isolated=false`，报停。
- `--count N`（1–12，仅 panel）将首选和备选均不可用的席记入 `skipped_seats`、顺延，不足用内置只读补齐；省略则按序返回所有启用席，不可用直接落 `builtin_fallback`，空列表不补。
- `mode=panel` 按每席自身 `channel` / `fallbacks` 执行，不用外层 `channel` 派单；独立席可并发，多席非盲 Swarm 须显式加 `--no-blind` 才能并发共享板（`shared_swarm_board`）。按解析值执行，不猜模型或静默升贵。预检不可用/未启动失败才顺序降级；启动后失败/断线先核对 `git status`，优先原会话，禁把已写任务当新单重发。
- **并发与写入边界**：按真实依赖拆单，不按 Wave 机械等待。以下场景默认同回合并发：多路只读侦察、修改路径互不重叠的模块，或上游核心代码/契约已落盘仅剩补测/回归时的下游改造。
  - **路径不相交**：可直接在同工作区并发；各自任务书限定允许文件与定点检查命令（避开同时跑抢锁/抢端口的全量构建或全仓测试），并在 `Skip` 标明并发席位负责的路径防误报；主代理按各自授权路径核对 `git diff`。
  - **路径重叠或重型构建**：改用隔离工作区（Swarm / `invoke_subagent` 用 `workspace:"share"`，CLI 通道由主代理在 `<repo>/tmp/` 下免询建临时 `worktree` 隔离改/提交，确认合回目标分支且无残留即清，遇冲突或他人改动停报），或退回串行；销毁隔离工作区前先合回改动。

## 执行与结果

`cli` 用常驻包装器（`sa-agy` 仅用于显式配置的 AGY ACP；禁用 `agy -p` 派单）。只读 CLI 侦察日志统一用 `tmp/scout/<名>.jsonl`（兼容交付守卫脚本），写任务用 `tmp/<任务>/<名>.jsonl`：

```bash
PLUGIN_BIN=~/.gemini/config/plugins/agy-cockpit/runtime/bin
"$PLUGIN_BIN/sa-run.sh" tmp/<任务或scout>/<名>.jsonl "$PLUGIN_BIN/sa-<engine>" <参数> --prompt "<任务书>"
```

前台包装器覆盖同名日志；续接换新文件，建议核心名 ≤10 字。同工作线续接约 ≤3 轮，膨胀新开。异步派单后由宿主工具后台/超时兜底：AGY 宿主用 `run_command(WaitMsBeforeAsync:500)` + `schedule`（轻侦察 `120s` / 慢轨 `300s`，`TimerCondition:"any"`），停止用 `manage_task(kill)`；Codex/Grok 宿主用各自终端后台与约 `120s`/`300s` 兜底跟进。派出同回合先向用户简述分工再切后台等待唤醒。

| 包装器 | 模型 / effort | 续接 |
|---|---|---|
| `sa-agy` | `--model <model>`（完整 ID，不另传 effort） | `--conversation <id>` |
| `sa-codex` | `-m <model> --effort <effort>` | `resume <id>` |
| `sa-droid` | `-m <model> -r <effort>` | `-s <id>` |
| `sa-grok` | `-m <model> --effort <effort>` | `-r <id>` |
| `sa-pi` | `-m <model> --thinking <effort>`；也接受 `-m <model>:<effort>` | `--session <session_file>` |

effort 为空省略对应参数。Pi 仅识别受支持的 effort 后缀，显式 `--thinking` 优先。**续接**优先取 stdout 首条 `▶ <engine> 会话 <id>` 的实际引擎和 ID。Pi 会话行带 `…`、路径不存在或需确认路径完整时，不用卡片值，直接定向读 `.jsonl` 头部 `init.session_file`；核实文件存在才续接，禁读全文。

**正文** ≤8,000 B 只读 stdout；有 `完整报告：<path>.md` 只 `read_file` 该文件一次，禁盲读 `.jsonl`。除上述 Pi 例外，禁为取正文或 ID 翻 `.jsonl`；仅异常/断线排障查末行。发布失败看 stderr，无可靠 ID 不猜。

- `invoke_subagent`（AGY 内置）：5 个角色均解析为 `self`。`Model` 取解析的 `model`，只允许 `flash` / `inherit` / `pro`，禁用 `flash_lite`。
  - 优先用 `define_subagent(EnableWriteTools=True, EnableSubagentTools=False)` 保留命令执行能力、硬禁孙代理，再以定义的类型名作为 `TypeName` 调用 `invoke_subagent`，可并发多个独立席。
  - `read_only: true` 须在任务书明禁写、改、删文件，只运行授权的只读命令。
  - 同任务用 `send_message(Recipient=<原conversationId>)` 续接，不重新派单；派出后挂 `schedule(DurationSeconds=300, TimerCondition="any")` 防漏唤醒。
- `resolve.py` 返回 `channel:"swarm"` 即授权主代理调用 Swarm：先 `swarm(action:"models", all:true)` 核实精确模型 ID，再 `swarm(action:"add", ...)`；`read_only: true` 须在任务书明禁写、改、删文件。取回结论后立即 `swarm(action:"kill", name:...)`；仅盲审或互不相关任务（防共享板串扰）须串行回收，同一任务的非盲并行子任务可并发，有写冲突或独立构建需求时用 `workspace:"share"`（`kill` 前先合回改动）。
- 运维、调试及手挂守卫见 [README](../../README.md#runtime-operations)。

## 任务书 Schema

开头标「被派出子代理任务书」；只读标「被派出子代理 · 纯只读」。主代理必填：

```md
## Title
≤10 字核心任务名（Sidecar 标签）
## Goal
一句可验结果；scout 限 1–3 个事实问题
## Anchors
有精确锚点时给 path:Lstart-Lend / 符号 / 已核实状态；首轮未知排查派 scout 无需先摸出行号，给待查现象、搜索起点或关键字即可
## Skip
排除范围、已排除路径、禁扫生成物（如 node_modules/、dist/）
## Scope / DoD
读写边界、允许文件、与本次改动直接相关的最小定点验证命令或产物验收口径；命中工作区强约束（如 UI 零噪音、安全默认关闭）时按需点名补 1 句
```

禁内联大段代码/diff/日志/他席报告，给锚点。`read_only: true` 明禁写/改/删文件；仅用户明确要求派出时才派 `expert` 或 `panel`，只读复核不列改动/自修授权。`expert --read-only` 按实际被审材料为入口（代码改动看 `git diff -- <允许文件>` 及直接调用方，方案/文档/规则看原稿与约束，不强造空 diff）。独立盲审主代理不充任席位，各席同材料、互不可见、禁共享板；可预先给客观 `facts.md`（不得含主代理/他席判断或结论）。知情复验另标，可传短 diff / 锚点及首错，不冒充盲审。

**读取与反查（跨模型）**：已有锚点并发按行段读；围绕待证问题批搜字段/事件/符号的实际消费者，不按文件表通读。仅修改或删除既有契约、共享状态及配置时，才反查生产者、字面/正则消费者、反写与替代路径，并在验收时反向核实闭环。证据闭环即停，缺口直报，不设机械文件数/轮次上限。

### 最小安全须知（按通道附任务书）

- 所有任务（已挂 guard 也须附）：禁派生、Git 写（commit/push/pull/merge，建删分支/worktree）、部署及读 `.env`/凭据；只读另禁写、改、删文件。仅在授权范围，先 `git status --short`，他人改动勿动并列出；缺信息/矛盾/超权/遇拒停报，不绕过。可写任务只做目标内最小实现，禁顺手重构或超范围加料（额外建议仅写入报告“额外考虑”不动手），仅跑 DoD 最小定点检查；仅因本改动局部笔误/格式/类型首错可原会话自修 ≤1 次，否则停。
- `invoke_subagent(self)` 及自定义子代理、`droid`/`pi`/`swarm` 和未挂钩子的 `codex/grok` 均无 `sa-guard` 运行时拦截；其只读仅为治理约束，非 OS 沙箱。

## 报告与闭环

（仅子代理交付用，禁用于直接回复用户）`状态｜已证结论(path:line)｜检查命令与退出码/首错｜未验证/阻断`。评审分已证缺陷/边界风险/额外考虑；事实与推测分开，禁背景铺垫或复述任务书。侦察 ≤5 条，列查过范围、不提改写。

主代理派前留 `git status` 基线，默认亲自完成**双关验收**（除非用户明确要求，禁派子代理验收/review；验收与 review 本身不构成修改授权）：
1. **需求终审**：逐条对照用户原始需求与边界，确认各子任务合并后整体是否真正解决用户问题，逐项标明已满足 / 未满足 / 未验证。
2. **工程核验与反膨胀审查**：按实际交付物核对改动路径/`git diff` 与实跑检查、方案原稿约束或侦察证据链，同时审查有无顺手重构、多余抽象/兜底或违反工作区核心原则的噪音；单文件 ≤20 行内小噪音主代理直接裁净并重跑定点检查，成片过度设计打回原会话精简复验。验收中若发现未知异常需重新取证，取证交 `scout`，判断归主代理。

越界即止损，仅撤回确认属本任务的越界改动。若按用户要求启用了 `panel`，复核各席证据、汇总共识/分歧交用户拍板。返工只发定位/现象/首错给原会话、只重跑失败项；连续两轮失败停下诊断。
