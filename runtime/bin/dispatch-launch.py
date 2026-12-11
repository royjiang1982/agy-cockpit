"""Turn the resolver's JSON into a NUL-delimited argv for sa-run.sh."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_runtime.session_handoff import load_session_ledger


def launch_args(route, sid, resume_engine):
    if route["mode"] in ("disabled", "degraded"):
        raise ValueError(f"dispatch policy is {route['mode']} ({route['reason']})")
    if route["mode"] == "panel":
        raise ValueError("select one panel seat with --expert or --seat")
    if route["channel"] != "cli":
        raise ValueError(f"route uses {route['channel']}; use that tool instead")
    args = route["cli_args"]
    if sid:
        engine = route["engine"]
        if resume_engine and resume_engine != engine:
            raise ValueError(f"cannot resume {resume_engine} on {engine}; start a new session")
        owner = (load_session_ledger(sid) or {}).get("agent") or ("pi" if sid.endswith(".jsonl") else "")
        if owner and owner != engine:
            raise ValueError(f"cannot resume {owner} on {engine}; start a new session")
        args = [*args, route["resume_flag"], sid]
    return args


if __name__ == "__main__":
    try:
        sys.stdout.buffer.write(b"\0".join(arg.encode() for arg in launch_args(json.load(sys.stdin), *sys.argv[1:])))
    except (OSError, ValueError) as exc:
        sys.exit(f"sa-run.sh error: {exc}")
