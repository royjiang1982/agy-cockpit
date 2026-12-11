---
name: cockpit-dispatch
description: >-
  主代理按 Cockpit 规则查路由、派单、续接及验收时使用；被派出子代理与 Swarm Worker 禁激活。
---

# Cockpit 派发协议

## 路由与盲审纪律
- 每次新派发前必须现查 `~/.gemini/config/plugins/agy-cockpit/skills/cockpit-dispatch/scripts/resolve.py --role <role>`（仅同一回复内同角色同参数并发可共用当次结果）。禁跨轮复用历史路由，禁用 `--all` 缓存代替单角色现查（只读 `expert` 须带 `--read-only`）。
- `panel` 默认独立盲审：独立席可并发；若多席落 Swarm 须按 `order` 串行 `add → 收结论 → kill`，确认回收再开下一席，禁共享板互看；仅用户明确要求同板讨论时加 `--no-blind`。主代理不充任盲审席位。
- 仅预检不可用才按 `fallbacks` 顺序降级；启动后断线先核 `git status`，优先续接原会话，禁把已写任务当新单重发。

## 隔离与执行
- 路径不相交可同工作区并发（任务书各自限定允许文件与定点测试）；路径重叠或重型构建改用 `workspace:"share"` 或 `<repo>/tmp/` 临时 `worktree` 隔离，合回后再销毁。
- 路由为 `channel:"cli"` 时用插件 `runtime/bin/` 下的 `sa-run.sh tmp/<任务或scout>/<名>.jsonl --role <role> [--read-only] [--expert <名> | --seat <序号>] "<任务书>"`，禁手写引擎和模型。序号含停用席；续接加 `--resume <id>` 并换日志名，可用 `--resume-engine <引擎>` 核对；切引擎须新开会话。
- 异步派单后切后台，先向用户简述分工；兜底：轻侦察 120s / 慢轨与内置 300s（`TimerCondition:"any"`）。优先读 stdout 或 `完整报告：<path>.md`，禁盲读 `.jsonl`（Pi 会话行带 `…` 截断时仅查头部 `init.session_file`）。
- `invoke_subagent` 优先 `define_subagent(EnableWriteTools=True, EnableSubagentTools=False)` 禁孙代理，续接用 `send_message`。
- `resolve.py` 返回 `channel:"swarm"` 即授权主代理调用 Swarm：先 `models` 核实精确 ID，用完即 `kill`，盲审及互不相关任务均须串行回收防共享板串扰。

## 任务书结构与安全须知
- 开头标「被派出子代理任务书」或「被派出子代理 · 纯只读」，含 `## Title`（≤10 字）、`## Goal`、`## Anchors`、`## Skip`、`## Scope / DoD`，禁内联大段代码或日志。
- 无运行时 guard 的通道（`invoke_subagent`、`droid`/`pi`/`swarm`、未挂钩子 CLI）须在任务书明写：`SA_SUBAGENT=1`，禁派生、禁 Git 写、禁部署与读 `.env`/凭据；只读明禁写/改/删文件；可写仅最小实现、首错原会话自修 ≤1 次。

## 验收与熔断
- 主代理留 `git status` 基线并亲自做需求终审与工程/反膨胀核验；越界仅撤回本任务越界改动；连续两轮失败停下诊断。
- 知情复验另标不冒充盲审；运维与外挂守卫见 [README](../../README.md#runtime-operations)。
