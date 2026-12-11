#!/usr/bin/env python3
"""Inspect the effective Cockpit route without connecting to the sidecar."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "sidecars" / "cockpit"))
import dispatch_policy


_CLI_TEMPLATES = {
    # Model flag, optional effort flag, and session resume flag or subcommand.
    "agy": ("--model", None, "--conversation"),
    "codex": ("-m", "--effort", "resume"),
    "droid": ("-m", "-r", "-s"),
    "grok": ("-m", "--effort", "-r"),
    "pi": ("-m", "--thinking", "--session"),
}


def _attach_cli_templates(obj):
    if isinstance(obj, list):
        return [_attach_cli_templates(item) for item in obj]
    if not isinstance(obj, dict):
        return obj
    result = {key: _attach_cli_templates(value) for key, value in obj.items()}
    engine = obj.get("engine")
    if obj.get("channel") == "cli" and engine in _CLI_TEMPLATES:
        model_flag, effort_flag, resume_flag = _CLI_TEMPLATES[engine]
        cli_args = [f"sa-{engine}", model_flag, obj["model"]]
        if effort_flag and (effort := obj.get("effort")):
            cli_args.extend([effort_flag, effort])
        result.update(cli_args=cli_args, resume_flag=resume_flag)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--role", choices=dispatch_policy.ROLE_READ_ONLY)
    action.add_argument("--all", action="store_true")
    action.add_argument("--capabilities", action="store_true")
    parser.add_argument("--policy-path", type=Path)
    parser.add_argument("--state-path", type=Path)
    parser.add_argument("--count", type=int, help=f"panel seat count (1–{dispatch_policy.MAX_PANEL_COUNT})")
    selector = parser.add_mutually_exclusive_group()
    selector.add_argument("--expert", help="select a named panel seat")
    selector.add_argument("--seat", type=int, help="select a panel seat by 1-based policy order")
    parser.add_argument("--read-only", action="store_true", help="require a read-only role route")
    isolation = parser.add_mutually_exclusive_group()
    isolation.add_argument("--blind", action="store_true", help="keep panel seats isolated (default; --role panel only)")
    isolation.add_argument("--no-blind", action="store_true", help="allow panel Swarm seats to share a board (--role panel only)")
    args = parser.parse_args(argv)
    if (args.expert is not None or args.seat is not None) and args.role != "panel":
        parser.error("--expert and --seat can only be used with --role panel")
    if args.read_only and args.role is None:
        parser.error("--read-only can only be used with --role")
    if args.blind and args.role != "panel":
        parser.error("--blind can only be used with --role panel")
    if args.no_blind and args.role != "panel":
        parser.error("--no-blind can only be used with --role panel")
    if args.count is not None:
        if args.role != "panel":
            parser.error("--count can only be used with --role panel")
        if not 1 <= args.count <= dispatch_policy.MAX_PANEL_COUNT:
            parser.error(f"--count must be an integer from 1 to {dispatch_policy.MAX_PANEL_COUNT}")
    if args.capabilities:
        result = dispatch_policy.probe_capabilities()
    elif args.all:
        result = dispatch_policy.resolve_all(policy_path=args.policy_path, state_path=args.state_path)
    else:
        try:
            result = dispatch_policy.resolve_role(args.role, policy_path=args.policy_path, state_path=args.state_path,
                                                  count=args.count, read_only=args.read_only, blind=not args.no_blind,
                                                  expert=args.expert, seat=args.seat)
        except ValueError as exc:
            parser.error(str(exc))
    print(json.dumps(_attach_cli_templates(result), ensure_ascii=False, allow_nan=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
