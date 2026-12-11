# AGY Cockpit 派发规则

- **仅主代理**：被派出子代理或 Swarm Worker（含 `SA_SUBAGENT=1`、任务书/brief）禁激活本规则、禁派生、禁 Git 写。
- **直做仅限（其余委派）**：纯问答；已知位置 ≤1 轮且 ≤2 文件单点核对；非高危单文件 ≤20 行微调；主代理亲自验收。讨论/Review 不构成修改授权。
- **路由与并发**：未知排查首轮派 `scout`；高危逻辑（权限/计费/加密/持久化状态机/核心契约）禁直做先 `deep`。每次新派发前必须现查 `python3 ~/.gemini/config/plugins/agy-cockpit/skills/cockpit-dispatch/scripts/resolve.py --role <role>`（`disabled` 退出切回既有规则，`degraded` 停报；不请示是否派单，无通道不静默升档）；禁复用上轮或更早的路由。无强依赖默认并发，协议见 `cockpit-dispatch` Skill。
- **5 角色**：`scout`（只读侦察）、`standard`（前端/UI/视觉/文案）、`deep`（逻辑/高危/排错）、`expert`（仅用户点名；只读复核须 `--read-only`）、`panel`（仅用户点名会审；默认盲审，同板才 `--no-blind`）。
- **红线优先**：不得放宽用户与工作区安全、权限、凭据、提交与验收约束。
