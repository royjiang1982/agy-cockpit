"""Local dispatch preferences and capability-only routing (never runs a model)."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
import shutil
import threading
from pathlib import Path
from unicodedata import category

import dispatch_models  # Adds the bundled runtime to sys.path.
from cockpit_io import atomic_write_text, find_cli_bin
from agent_runtime.policy_contract import (
    EFFORTS, resolve_effective_effort, resolve_policy_path, strict_json_loads, valid_model,
)

DATA_DIR = Path.home() / ".gemini/antigravity/sidecar_data/statusline"
STATE_PATH = DATA_DIR / "view_state.json"
SCHEMA_VERSION = 1
ROLE_READ_ONLY = {"scout": True, "standard": False, "deep": False, "expert": False, "panel": True}
ENGINES = ("agy", "codex", "droid", "grok", "pi")
CHANNELS = ("cli", "invoke_subagent", "swarm")
NATIVE_MODELS = ("flash", "inherit", "pro")
MAX_PANEL_COUNT = 12
_LOCK, _REAL_WHICH = threading.Lock(), shutil.which
_BUNDLED_BIN = Path(__file__).resolve().parents[2] / "runtime" / "bin"
_EXTRA_WRAPPER_DIRS = (Path.home() / ".gemini/config/bin", Path.home() / ".local/bin")
_CLI_BIN_DIRS = (Path.home() / ".local/bin", Path.home() / ".grok/bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin"), Path("/usr/bin"), Path("/bin"))

def _has_wrapper(engine):
    exe = f"sa-{engine}"
    if not shutil.which(exe):
        if shutil.which is not _REAL_WHICH or not os.environ.get("PATH"):
            return False
        env_bin = os.environ.get("SA_RUNTIME_BIN")
        dirs = (Path(env_bin),) if env_bin else (*_EXTRA_WRAPPER_DIRS, _BUNDLED_BIN)
        if not any((d / exe).is_file() and os.access(d / exe, os.X_OK) for d in dirs):
            return False
    return find_cli_bin(engine, extra_dirs=_CLI_BIN_DIRS, ttl=0) is not None

class PolicyConflictError(Exception):
    """The revision has changed or the on-disk policy cannot be safely edited."""

def _target(engine, model, effort="", channel="cli", **extras):
    return dict(channel=channel, engine=engine, model=model, effort=effort, **extras)

def default_policy():
    primaries = {"scout": "flash", "standard": "inherit", "deep": "inherit", "expert": "inherit"}
    roles = {name: dict(read_only=ROLE_READ_ONLY[name], primary=_target("agy", model, channel="invoke_subagent"))
             for name, model in primaries.items()}
    roles["panel"] = dict(read_only=True, seats=[
        _target("agy", model, channel="invoke_subagent", enabled=True) for model in ("pro", "inherit", "flash")
    ])
    return dict(schema_version=SCHEMA_VERSION, revision=1, enabled=True, external_enabled=True,
                allow_swarm=False, codex_fast=True,
                roles=roles, fallbacks={})

def _fields(obj, required, optional=()):
    if not isinstance(obj, dict) or not set(required) <= obj.keys() or obj.keys() - set(required) - set(optional):
        raise ValueError("unexpected or missing policy fields")
def _bool(value):
    if type(value) is not bool:
        raise ValueError("policy switches must be boolean")
def _revision(value):
    if type(value) is not int or value < 1:
        raise ValueError("revision must be a positive integer")
def _validate_target(target, allow_enabled=False, allow_expert=False):
    optional = (("enabled",) if allow_enabled else ()) + (("expert",) if allow_expert else ())
    _fields(target, ("channel", "engine", "model", "effort"), optional)
    channel, engine, model, effort = (target[key] for key in ("channel", "engine", "model", "effort"))
    if channel not in CHANNELS or engine not in ENGINES or effort not in EFFORTS or not valid_model(model):
        raise ValueError("invalid dispatch target")
    if channel != "cli" and engine != "agy":
        raise ValueError("native targets must use agy")
    if channel == "invoke_subagent" and model not in NATIVE_MODELS:
        raise ValueError("invalid invoke_subagent model")
    if "enabled" in target:
        _bool(target["enabled"])
    copy = dict(target)
    if "expert" in copy:
        value = copy.pop("expert")
        if not isinstance(value, str):
            raise ValueError("panel expert must be a string")
        if name := value.strip():
            if len(name) > 40 or any(category(c) in ("Cc", "Zl", "Zp") for c in value):
                raise ValueError("panel expert must be at most 40 characters with no controls or line breaks")
            copy["expert"] = name
    return copy

def validate_policy(payload):
    """Validate a complete v1 policy and discard retired quota and Droid fallbacks."""
    switches = ("enabled", "external_enabled", "allow_swarm", "codex_fast")
    _fields(payload, ("schema_version", "revision", "roles", "fallbacks", *switches), ("quota_fallback",))
    if type(payload["schema_version"]) is not int or payload["schema_version"] != SCHEMA_VERSION:
        raise ValueError("unsupported schema_version")
    _revision(payload["revision"])
    for name in switches:
        _bool(payload[name])
    _fields(payload["roles"], ROLE_READ_ONLY)
    roles = {}
    for name, read_only in ROLE_READ_ONLY.items():
        role = payload["roles"][name]
        field = "seats" if name == "panel" else "primary"
        _fields(role, (field,), ("read_only",))
        if "read_only" in role and role["read_only"] is not read_only:
            raise ValueError("read_only is fixed by role")
        targets = role[field] if field == "seats" else [role[field]]
        if not isinstance(targets, list):
            raise ValueError("panel seats must be a list")
        panel = field == "seats"
        copies = [_validate_target(target, allow_enabled=panel, allow_expert=panel) for target in targets]
        experts = [target["expert"] for target in copies if "expert" in target]
        if len(experts) != len(set(experts)):
            raise ValueError("duplicate panel expert name")
        roles[name] = {field: copies if field == "seats" else copies[0], "read_only": read_only}
    fallbacks = payload["fallbacks"]
    if not isinstance(fallbacks, dict):
        raise ValueError("fallbacks must be an object")
    active_fallbacks = {}
    for key, targets in fallbacks.items():
        engine, sep, model = key.partition(":") if isinstance(key, str) else ("", "", "")
        if not sep or engine not in ENGINES or not valid_model(model) or not isinstance(targets, list):
            raise ValueError("invalid fallback key or list")
        copies = [_validate_target(target, allow_enabled=True) for target in targets]
        retained = [target for target in copies if target["engine"] != "droid"]
        if retained or not targets:
            active_fallbacks[key] = retained
    policy = dict(payload, roles=roles, fallbacks=active_fallbacks)
    policy.pop("quota_fallback", None)
    return policy

def policy_file_path(policy_path=None, *, state_path=None):
    return resolve_policy_path(policy_path, state_path=state_path or STATE_PATH)

def load_policy(policy_path=None):
    """Return policy and disk health without writing anything."""
    try:
        path = policy_file_path(policy_path)
        payload = strict_json_loads(path.read_text(encoding="utf-8"))
        return dict(policy=validate_policy(payload), exists=True, degraded=False, read_only_warning=None)
    except FileNotFoundError:
        return dict(policy=default_policy(), exists=False, degraded=False, read_only_warning=None)
    except (OSError, ValueError, RuntimeError):
        return dict(policy=default_policy(), exists=True, degraded=True,
                    read_only_warning="Policy is unreadable, invalid, or uses an unsupported schema; it was not changed.")

@contextmanager
def _policy_file_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep this inode stable across os.replace(policy) and across writers.
    fd = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)

def _write_policy(payload, expected_revision, policy_path):
    _revision(expected_revision)
    path = policy_file_path(policy_path)
    with _LOCK, _policy_file_lock(path):
        current = load_policy(path)
        if current["degraded"]:
            raise PolicyConflictError(current["read_only_warning"])
        if current["policy"]["revision"] != expected_revision:
            raise PolicyConflictError("policy revision changed; reload before saving")
        updated = dict(payload, revision=expected_revision + 1)
        atomic_write_text(path, json.dumps(updated, ensure_ascii=False, indent=2) + "\n")
        return updated

def save_policy(payload, *, expected_revision, policy_path=None):
    policy = validate_policy(payload)
    if policy["revision"] != expected_revision:
        raise ValueError("payload and expected revision do not match")
    return _write_policy(policy, expected_revision, policy_path)

def reset_policy(*, expected_revision, policy_path=None):
    return _write_policy(default_policy(), expected_revision, policy_path)

def probe_capabilities():
    """Report available executables and default policy models."""
    policy = default_policy()
    models = {engine: set() for engine in ENGINES}
    for role in policy["roles"].values():
        for target in role.get("seats") or [role["primary"]]:
            models[target["engine"]].add(target["model"])
    for chain in policy["fallbacks"].values():
        for target in chain:
            models[target["engine"]].add(target["model"])
    return dict(available_engines=[engine for engine in ENGINES if _has_wrapper(engine)],
                models={engine: sorted(names) for engine, names in models.items()})

def _selection(target, policy, caps, state_path, *, read_only):
    channel, engine, raw_model, effort = (target[key] for key in ("channel", "engine", "model", "effort"))
    if not target.get("enabled", True):
        return None, "candidate_disabled"
    model = raw_model
    if channel == "cli":
        if not policy["external_enabled"]:
            return None, "external_disabled"
        if engine not in caps.get("available_engines", ()):
            return None, "cli_unavailable"
        codex_rpc = policy["external_enabled"] and "codex" in caps.get("available_engines", ())
        model = dispatch_models.resolve_model_id(engine, raw_model, effort, agy_state_path=state_path, allow_codex_rpc=codex_rpc)
    elif channel == "swarm":
        if not policy["allow_swarm"]:
            return None, "swarm_disabled"
        model = dispatch_models.resolve_model_id("agy", raw_model, effort, agy_state_path=state_path, allow_codex_rpc=False)
    selected = dict(target, model=model, mode=channel, read_only=read_only)
    selected.pop("enabled", None)
    if channel == "cli" and engine == "codex":
        selected["codex_fast"] = policy["codex_fast"]
    if channel == "invoke_subagent":
        selected["type"] = "self"
    elif channel == "swarm":
        selected["requires_model_check"] = True
    return selected, None

def _builtin_tail(name, read_only):
    model = {"scout": "flash", "standard": "inherit", "panel": "flash"}.get(name, "pro")
    return dict(mode="invoke_subagent", channel="invoke_subagent", engine="agy", model=model,
                effort="", type="self", read_only=read_only, reason="builtin_fallback")

def _resolve_target(primary, name, policy, caps, state_path, *, read_only):
    effort = "" if primary["effort"] == "same" else primary["effort"]
    engine, raw_model = primary["engine"], primary["model"]
    resolved_model = raw_model
    if primary["channel"] == "cli" and policy["external_enabled"] and engine in caps.get("available_engines", ()):
        resolved_model = dispatch_models.resolve_model_id(engine, raw_model, effort, agy_state_path=state_path, allow_codex_rpc="codex" in caps.get("available_engines", ()))
    keys = dispatch_models.fallback_lookup_keys(engine, raw_model, resolved_model, effort)
    chain = next((policy["fallbacks"][k] for k in keys if k in policy["fallbacks"]), [])
    # Resolve CLI defaults from the primary even if it will be skipped.
    source_engine = engine if primary["channel"] == "cli" else ""
    inherited_effort = resolve_effective_effort(raw_model, effort, engine=source_engine)
    available, skipped = [], []
    for i, target in enumerate([primary, *chain]):
        if i > 0 and target["engine"] == "droid":
            continue
        candidate = dict(target, effort=inherited_effort) if target["effort"] == "same" else target
        result, why = _selection(candidate, policy, caps, state_path, read_only=read_only)
        if result is None:
            skipped.append(dict(channel=target["channel"], engine=target["engine"], model=target["model"], reason=why))
        elif not any(all(prior[k] == result[k] for k in ("channel", "engine", "model", "effort")) for prior in available):
            available.append(dict(result, reason="primary" if i == 0 else "fallback"))
    tail = _builtin_tail(name, read_only)
    if not any(all(prior[k] == tail[k] for k in ("channel", "engine", "model", "effort")) for prior in available):
        available.append(tail)
    selected, *fallbacks = available
    return dict(selected, fallbacks=fallbacks, skipped=skipped)

def _panel_seat_meta(seat, swarm_count, *, blind):
    if seat["channel"] != "swarm":
        seat.update(blind_isolated=True, blind_reason="independent_concurrent_call")
    elif swarm_count == 1:
        seat.update(blind_isolated=True, blind_reason="single_swarm_seat", swarm_execution="single")
    elif blind:
        seat.update(blind_isolated=True, blind_reason="serial_swarm_kill", swarm_execution="serial")
    else:
        seat.update(blind_isolated=False, blind_reason="shared_swarm_board")

def _resolve_panel_seat(seat, order, policy, caps, state_path, *, read_only):
    res = _resolve_target(seat, "panel", policy, caps, state_path, read_only=read_only)
    res["order"] = order
    if expert := seat.get("expert"):
        res["expert"] = expert
        for skipped in res["skipped"]:
            skipped["expert"] = expert
    return res

def _find_panel_seat(seats, expert, order):
    selector = f"expert {expert!r}" if expert is not None else f"seat {order}"
    for i, seat in enumerate(seats, 1):
        if (seat.get("expert") == expert if expert is not None else i == order):
            if not seat.get("enabled", True):
                raise ValueError(f"panel {selector} is disabled")
            return i, seat
    raise ValueError(f"panel {selector} not found")

def _resolve_panel(config, policy, caps, count, state_path, *, read_only, blind):
    seats, skipped = [], []
    for i, seat in enumerate(config["seats"], 1):
        if not seat.get("enabled", True):
            continue
        res = _resolve_panel_seat(seat, i, policy, caps, state_path, read_only=read_only)
        if count is None or res["reason"] in ("primary", "fallback"):
            seats.append(res)
            if len(seats) == count:
                break
        else:
            why = res["skipped"][0]["reason"] if res["skipped"] else "unavailable"
            skipped.append(dict(order=i, channel=seat["channel"], engine=seat["engine"], model=seat["model"], reason=why))
            if "expert" in res:
                skipped[-1]["expert"] = res["expert"]
            if blind:
                skipped[-1]["skipped"] = res["skipped"]
    next_order = len(config["seats"]) + 1
    for i in range(next_order, next_order + (count or 0) - len(seats)):
        tail = _builtin_tail("panel", read_only)
        seats.append(dict(tail, order=i, fallbacks=[], skipped=[]))
    swarm_count = sum(seat["channel"] == "swarm" for seat in seats)
    shared_swarm = swarm_count >= 2 and not blind
    for seat in seats:
        _panel_seat_meta(seat, swarm_count, blind=blind)
    channels = {seat["channel"] for seat in seats}
    out = dict(mode="panel", channel=next(iter(channels)) if len(channels) == 1 else "panel", read_only=True, seats=seats,
               blind_isolated=bool(seats) and not shared_swarm,
               reason=("shared_swarm_board" if shared_swarm else "panel_seats" if seats else "no_enabled_seats"))
    if blind and swarm_count >= 2:
        out["swarm_execution"] = "serial"
    return dict(out, skipped_seats=skipped) if skipped else out

def _degraded_route(read_only, warning):
    return dict(mode="degraded", channel="direct", read_only=read_only, degraded=True,
                reason="policy_corrupted", warning=warning)

def degraded_all(warning):
    return {role: _degraded_route(read_only, warning) for role, read_only in ROLE_READ_ONLY.items()}

def resolve_role(role, policy=None, capabilities=None, *, policy_path=None, state_path=None, count=None, read_only=False,
                 blind=True, expert=None, seat=None):
    if role not in ROLE_READ_ONLY:
        raise ValueError("unknown dispatch role")
    single_seat = expert is not None or seat is not None
    if single_seat and role != "panel":
        raise ValueError("--expert and --seat can only be used with --role panel")
    if expert is not None and seat is not None:
        raise ValueError("--expert and --seat are mutually exclusive")
    if expert is not None and (not isinstance(expert, str) or not expert.strip()):
        raise ValueError("panel expert name must not be empty")
    if seat is not None and (type(seat) is not int or seat < 1):
        raise ValueError("panel seat must be a positive integer")
    effective_ro = bool(ROLE_READ_ONLY[role] or read_only)
    if policy is None:
        if (loaded := load_policy(policy_path))["degraded"]:
            return _degraded_route(effective_ro, loaded["read_only_warning"])
        policy = loaded["policy"]
    if count is not None and (type(count) is not int or not 1 <= count <= MAX_PANEL_COUNT):
        raise ValueError(f"panel count must be an integer from 1 to {MAX_PANEL_COUNT}")
    if not policy["enabled"]:
        return dict(mode="disabled", channel="direct", reason="dispatch_disabled")
    caps = probe_capabilities() if capabilities is None else capabilities
    cfg = policy["roles"][role]
    if role == "panel":
        if single_seat:
            order, target = _find_panel_seat(cfg["seats"], expert.strip() if expert is not None else None, seat)
            res = _resolve_panel_seat(target, order, policy, caps, state_path, read_only=effective_ro)
            _panel_seat_meta(res, 1, blind=blind)
            return res
        return _resolve_panel(cfg, policy, caps, count, state_path, read_only=effective_ro, blind=blind)
    return _resolve_target(cfg["primary"], role, policy, caps, state_path, read_only=effective_ro)

def resolve_all(policy=None, capabilities=None, *, policy_path=None, state_path=None):
    if policy is None:
        if (loaded := load_policy(policy_path))["degraded"]:
            return degraded_all(loaded["read_only_warning"])
        policy = loaded["policy"]
    caps = probe_capabilities() if capabilities is None else capabilities
    return {role: resolve_role(role, policy, caps, state_path=state_path) for role in ROLE_READ_ONLY}
