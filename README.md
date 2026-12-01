# AGY Cockpit

[![Antigravity Plugin](https://img.shields.io/badge/Antigravity-Plugin-4285F4?logo=google&logoColor=white)](https://github.com/royjiang1982/agy-cockpit)
[![Version](https://img.shields.io/badge/version-1.2.2-0A7EA4)](./plugin.json)
[![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-2EA44F)](./LICENSE)

**English** | [简体中文](./README.zh-CN.md)

**AGY Cockpit** is a real-time observability cockpit and multi-engine subagent orchestration plugin for **Google Antigravity**. Monitor context window usage, prompt cache hit rate, TPS/TTFT, token spend, and model quotas in the side pane — and centrally manage multi-engine subagent routing, resident execution, and safety guard hooks.

## Preview

<table>
  <tr>
    <td align="center" width="50%">
      <img src="./docs/screenshots/cockpit-panel.png" alt="AGY Cockpit Real-Time Panel" width="380" />
      <br />
      <sub><b>Real-Time Cockpit Panel</b> (demo data)</sub>
    </td>
    <td align="center" width="50%">
      <img src="./docs/screenshots/dispatch-drawer.png" alt="Subagent Orchestration Settings Drawer" width="380" />
      <br />
      <sub><b>Subagent Orchestration Settings</b> (demo data)</sub>
    </td>
  </tr>
</table>

## Key Features

- **Real-Time Metrics Dashboard**: Tracks context window utilization, prompt cache hit rate, decode speed (TPS), time-to-first-token (TTFT), per-turn trends, model cost breakdown, subagent consumption, and live quota rings.
- **5-Role Subagent Orchestration**: Ships with the `cockpit-dispatch` skill and a zero-port local policy resolver (`resolve.py`) that routes tasks across 5 general-purpose roles with **AGY Built-in** (`invoke_subagent`: `flash` / `inherit` / `pro`, unified `self` type), **AGY Swarm** (exact AGY models with automatic `allow_swarm` sync), **AGY ACP** (`sa-agy`), and external CLIs (**Codex**, **Droid**, **Grok**, **Pi**). Defaults use **AGY Built-in** (`scout: Flash`, `standard`/`deep`/`expert: Inherit`):
  - `scout` (read-only fast research)
  - `standard` (UI, visual & content tasks)
  - `deep` (backend logic, architecture & data pipelines)
  - `expert` (on-demand deep troubleshooting & external review, invoked only when explicitly requested by the user)
  - `panel` (read-only multi-seat review, **blind-isolated by default**: single Swarm seat runs independently, multiple Swarm seats serialize via `add → kill` for zero cross-seat leakage; pass `--no-blind` for shared-board discussion)
- **Self-Contained Resident Runtime**: Bundles `sa-subagentd` (Unix socket daemon) and engine wrappers (`sa-codex`, `sa-droid`, `sa-grok`, `sa-pi`, plus `sa-agy` when **AGY ACP** is explicitly selected) along with `sa-run.sh` for persistent connection reuse and multi-turn session resume.
- **Native PreToolUse Safety Guard**: Automatically registers `hooks.json` (`sa-guard.sh agy`) to block recursive subagent spawning and high-risk shell/git commands inside subagent sessions, with a zero-Python fast path when no active subagent markers or live Swarm workers exist.

## Repository Layout

```text
agy-cockpit/
├── plugin.json                 # Antigravity plugin manifest
├── hooks.json                  # Native PreToolUse safety guard hook
├── install.sh                  # One-way installer with syntax & hash verification
├── rules/AGENTS.md             # Minimal always-on dispatch trigger rule
├── skills/cockpit-dispatch/    # 5-role dispatch skill + local policy resolver
├── runtime/                    # Self-contained resident daemon, wrappers, runner & sa-guard
└── sidecars/cockpit/           # Sidecar HTTP server, UI & unit tests
```

## Quickstart

```bash
# Install / sync into ~/.gemini/config/plugins/agy-cockpit
./install.sh

# Run Sidecar and all offline runtime suites
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s sidecars/cockpit -p "test_*.py"
PYTHONDONTWRITEBYTECODE=1 python3 -B runtime/tests/run_all.py

# Run only the safety guard
PYTHONDONTWRITEBYTECODE=1 python3 -B runtime/tests/test-sa-guard.py
```

After installation, reload Antigravity and open the **AGY Cockpit** panel from the sidebar (or click the **Settings** button inside the Subagents section to toggle orchestration takeover and customize per-role routes).

## Runtime Operations

- The bundled `sa-subagentd` uses `/tmp/dev-subagentd-$UID/daemon.sock` by default. Run `sa-subagentd status|restart|stop` from the installed plugin's `runtime/bin/`.
- For policy debugging, pass `resolve.py --policy-path <path>` and set `SA_DISPATCH_POLICY_PATH=<path>` for the runtime wrappers so they use that same policy. `sa-codex` reads `codex_fast` from the policy; override it per run with `--fast` or `--no-fast`.
- To enable the guard outside Antigravity, configure the host's PreToolUse hook in `~/.codex/hooks.json` or `~/.grok/config.toml` to invoke `~/.gemini/config/plugins/agy-cockpit/runtime/guard/sa-guard.sh` with the corresponding argument (`codex` or `grok`).
