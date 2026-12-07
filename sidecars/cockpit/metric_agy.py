"""AGY metrics fallback for subagents without a conversation database."""
from __future__ import annotations

import contextlib
import json
from pathlib import Path

import pricing
from agy_cost_events import step_update_time, transcript_model
from analyzer import _BUILTIN_SUBAGENT_MODEL_ENUM
from cockpit_io import SUBAGENT_APP_DIRS, BoundedCache, connect_readonly, log_lines, parse_iso_ts, serialized
from cost_schema import CostEvent
from metric_cache import _live_metrics, _publish_metrics
from metric_items import add_model_usage
from metric_rates import speed
from pricing import MODEL_MAP, canonical_model_label, calc_call_cost, estimate_source, model_quota_family, short_model_hint
from proto_wire import decode_proto
from subagent_labels import extract_prompt_title_info

_AGY_TRANSCRIPT_CACHE = BoundedCache(128)
_AGY_DB_PROMPT_CACHE = BoundedCache(256)


def read_agy_db_prompt_title(db_path: Path, mtime: float) -> tuple[str, bool]:
    cached = _AGY_DB_PROMPT_CACHE.get(db_path)
    if cached and cached[0] == mtime:
        return cached[1], cached[2]
    try:
        with contextlib.closing(connect_readonly(db_path)) as conn:
            row = conn.execute(
                "SELECT step_payload FROM steps WHERE step_type = 14 ORDER BY idx LIMIT 1"
            ).fetchone()
        payload = row[0] if row else None
        fields = next((v for k, t, v in decode_proto(payload or b"") if k == 19 and t == "bytes"), b"")
        prompt_fields = decode_proto(fields)
        prompt = next((v for k, t, v in prompt_fields if k == 2 and t == "bytes" and v), b"")
        if not prompt:
            prompt = b"".join(
                chunk for k, t, v in prompt_fields if k == 3 and t == "bytes"
                for inner_key, inner_type, chunk in decode_proto(v) if inner_key == 1 and inner_type == "bytes"
            )
        title, explicit = extract_prompt_title_info(prompt.decode("utf-8", errors="replace"))
    except Exception:
        return "", False
    _AGY_DB_PROMPT_CACHE.publish(db_path, (mtime, title, explicit), lambda entry: entry[0])
    return title, explicit


@serialized(lambda first, *args, **kwargs: str(first))
def analyze_agy_transcript_fallback(sub_or_path: str | Path, model_hint: str = "") -> dict | None:
    """Fallback analyzer when an `agy` subagent saved `transcript.jsonl` without `.db`."""
    candidates: list[Path] = []
    if isinstance(sub_or_path, Path) or (
        isinstance(sub_or_path, str) and (sub_or_path.endswith(".jsonl") or "/" in sub_or_path)
    ):
        cand = Path(sub_or_path)
        if cand.exists():
            candidates.append(cand)
    else:
        sub_id = str(sub_or_path)
        for _, base in SUBAGENT_APP_DIRS:
            tf = base / "brain" / sub_id / ".system_generated" / "logs" / "transcript_full.jsonl"
            t = base / "brain" / sub_id / ".system_generated" / "logs" / "transcript.jsonl"
            src = tf if tf.exists() else (t if t.exists() else None)
            if src is not None:
                candidates.append(src)

    for src in candidates:
        try:
            mtime = src.stat().st_mtime
        except Exception:
            continue
        eff_hint = model_hint
        if not eff_hint:
            cand_cid = str(sub_or_path) if not ("/" in str(sub_or_path)) else ""
            if not cand_cid and len(src.parents) >= 3 and src.parents[1].name == ".system_generated":
                cand_cid = src.parents[2].name
            b_enum = _BUILTIN_SUBAGENT_MODEL_ENUM.get(cand_cid)
            if b_enum and b_enum in MODEL_MAP:
                eff_hint = MODEL_MAP[b_enum][0]
        cache_key = (src, eff_hint, pricing.PRICING_EPOCH, pricing.get_model_map_epoch())
        cached = _AGY_TRANSCRIPT_CACHE.get(cache_key)
        if cached and cached[0] == mtime:
            return _live_metrics(cached[1])
        tot_in = 0
        tot_cache = 0
        tot_out = 0
        calls = 0
        gen_out = 0
        gen_dur = 0.0
        timed_steps = 0
        objs: list[dict] = []
        step_usage = {}
        latest_by_step = {}
        try:
            for line in log_lines(src):
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                index = len(objs)
                objs.append(obj)
                if obj.get("event") != "step_update":
                    continue
                update = obj.get("step_update") or {}
                usage = update.get("usage") or {}
                if not isinstance(usage, dict):
                    continue
                try:
                    counts = tuple(int(usage.get(key) or 0) for key in
                                   ("input_tokens", "cache_read_tokens", "output_tokens"))
                    raw_index = update.get("step_index")
                    step_index = int(raw_index) if raw_index is not None else None
                except (TypeError, ValueError, OverflowError):
                    continue
                if any(counts) and min(counts) >= 0:
                    if step_index is not None:
                        step_usage.pop(latest_by_step.get(step_index), None)
                        latest_by_step[step_index] = index
                    step_usage[index] = (*counts, step_index or 0)
        except Exception:
            continue
        if not objs:
            continue

        model = eff_hint
        tot_cost = 0.0
        cost_events: list[CostEvent] = []
        per_model_map: dict[str, dict] = {}

        new_turn = True
        user_prompt = None
        pending_steps = []
        for i, obj in enumerate(objs):
            created_at = parse_iso_ts(obj.get("created_at"))
            # The first later record at or after each start closes that timing
            # sample, even if intervening timestamps were absent or out of order.
            while created_at and pending_steps and pending_steps[-1][0] <= created_at:
                start, tokens = pending_steps.pop()
                if created_at > start:
                    gen_out += tokens
                    timed_steps += 1
                    gen_dur += created_at - start
            model = transcript_model(obj) or model
            if obj.get("type") == "USER_INPUT":
                new_turn = True
                if user_prompt is None:
                    user_prompt = obj.get("content") or ""
            inp = 0
            cache = 0
            out = 0
            t_start = 0.0
            s_idx = 0
            dur_sec = 0.0

            if obj.get("type") == "PLANNER_RESPONSE":
                inp = int(obj.get("input_tokens") or 0)
                cache = int(obj.get("cache_read_tokens") or 0)
                out = int(obj.get("output_tokens") or 0)
                t_start = created_at
                s_idx = int(obj.get("step_index") or 0)
            elif obj.get("event") == "step_update":
                su = obj.get("step_update") or {}
                if su.get("step_type") == "user_input":
                    new_turn = True
                    if user_prompt is None:
                        user_prompt = su.get("content") or su.get("text") or ""
                if i not in step_usage:
                    continue
                inp, cache, out, s_idx = step_usage[i]
                dur_sec = float(su.get("duration_seconds") or 0.0)
                t_start = step_update_time(obj, su) or mtime

            if inp > 0 or cache > 0 or out > 0:
                calls += 1
                tot_in += inp
                tot_cache += cache
                tot_out += out
                s_ts = float(t_start or mtime)
                c_cost = calc_call_cost(model, inp, cache, out, event_ts=s_ts)
                tot_cost += c_cost
                m_label = short_model_hint(model) or "Unknown"
                add_model_usage(per_model_map, m_label, calls=1, prompt=inp + cache,
                                input_tokens=inp, cache=cache, out=out, cost=c_cost)
                if c_cost > 0:
                    uid = f"{s_idx}:{inp}:{cache}:{out}:{int(s_ts)}"
                    fam = model_quota_family(model)
                    cost_events.append(CostEvent(round(s_ts, 3), round(c_cost, 8), fam, uid, inp, cache, out, int(new_turn),
                                        0, canonical_model_label(m_label)))
                    new_turn = False
                if dur_sec > 0 and out > 0:
                    gen_out += out
                    timed_steps += 1
                    gen_dur += dur_sec
                elif obj.get("type") == "PLANNER_RESPONSE" and t_start and out > 0:
                    pending_steps.append((t_start, out))

        last_obj = objs[-1]
        last_obj_ts = created_at or (mtime if last_obj.get("event") else 0.0)
        is_idle = bool(
            (last_obj.get("type") == "PLANNER_RESPONSE" and last_obj.get("status") == "DONE")
            or (last_obj.get("event") == "result")
        )
        prompt = tot_in + tot_cache
        hit_pct = (tot_cache * 100.0 / prompt) if prompt > 0 else None
        prompt_title, prompt_title_explicit = extract_prompt_title_info(
            user_prompt if isinstance(user_prompt, str) else ""
        )
        res = {
            "model": short_model_hint(model) or "Unknown",
            "calls": calls,
            "prompt": prompt,
            "prompt_title": prompt_title,
            "prompt_title_explicit": prompt_title_explicit,
            "in": tot_in,
            "cache": tot_cache,
            "hit_pct": hit_pct,
            "out": tot_out,
            "think": None, "resp": None, "cache_write": 0,
            **speed("step_est", gen_out, gen_dur, timed_steps), "cost_source": estimate_source(model),
            "cost": tot_cost,
            "cost_events": cost_events,
            "per_model": list(per_model_map.values()),
            "is_idle": is_idle,
            "last_ts": last_obj_ts,
        }
        return _publish_metrics(_AGY_TRANSCRIPT_CACHE, cache_key, mtime, res)
    return None
