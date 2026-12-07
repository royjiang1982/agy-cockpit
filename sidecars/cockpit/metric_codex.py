"""Read codex usage and performance from offline session records."""
from __future__ import annotations
from cockpit_io import finite_number, log_lines, parse_iso_ts
from cost_schema import CostEvent
from metric_items import add_model_usage
from pricing import calc_call_cost, canonical_model_label, estimate_source, model_quota_family
from metric_rates import speed, split
from metric_logs import _log_record
from subagent_labels import extract_prompt_title_info, is_codex_injected_user_message


def _codex_user_text(typ, pl) -> str:
    if typ == "event_msg" and pl.get("type") == "user_message":
        message = pl.get("message")
        return message if isinstance(message, str) else ""
    if typ == "response_item" and pl.get("type") == "message" and pl.get("role") == "user":
        content = pl.get("content")
        if isinstance(content, list):
            return "\n".join(block["text"] for block in content if isinstance(block, dict)
                             and block.get("type") in ("input_text", "text") and isinstance(block.get("text"), str))
    return ""


def read_codex(rollout, mtime):
    model = "gpt-6.1-sol"
    effort = ""
    tot_in = 0
    tot_cache = 0
    tot_out = 0
    tot_think = 0
    tot_cw = 0
    tot_cost = 0.0
    cost_events: list[CostEvent] = []
    per_model_map: dict[str, dict] = {}
    legacy_tc_list: list[tuple[float, str, str, dict, int]] = []
    last_legacy_tot_sig: tuple[int, ...] | None = None
    calls = 0
    gen_calls = 0
    first_tokens = []
    split_ok = True
    gen_out = 0
    gen_dur = 0.0
    last_req_ts: float | None = None
    last_task_event = ""
    saw_user_prompt = False
    prompt_title, prompt_title_explicit = "", False
    saw_modern = False
    task_serial = 0
    last_metered_task = None

    def _add_pm(m_raw: str, eff: str, c_p: int, c_i: int, c_c: int, c_o: int, c_cost: float) -> str:
        m_key = f"{m_raw} ({eff})" if eff else m_raw
        add_model_usage(per_model_map, m_key, calls=1, prompt=c_p, input_tokens=c_i,
                        cache=c_c, out=c_o, cost=c_cost, cache_write=max(0, c_p - c_i - c_c))
        return canonical_model_label(m_key)

    def _record_usage(ts, m_raw, eff, usage, task):
        nonlocal calls, tot_in, tot_cw, tot_cache, tot_out, tot_think, split_ok, tot_cost, last_metered_task
        calls += 1
        prompt = int(usage.get("input_tokens") or 0)
        cache = int(usage.get("cached_input_tokens") or 0)
        cw = int(usage.get("cache_write_input_tokens") or 0)
        inp = max(0, prompt - cache - cw)
        out = int(usage.get("output_tokens") or 0)
        reasoning = usage.get("reasoning_output_tokens")
        think = int(reasoning or 0)
        tot_in += prompt
        tot_cw += cw
        tot_cache += cache
        tot_out += out
        tot_think += think
        split_ok &= (not out or reasoning is not None) and 0 <= think <= out
        if prompt > 0 or out > 0:
            cost = calc_call_cost(m_raw, inp, cache, out, cw, event_ts=ts)
            tot_cost += cost
            label = _add_pm(m_raw, eff, prompt, inp, cache, out, cost)
            if cost > 0:
                cost_events.append(CostEvent(round(ts, 3), round(cost, 8), model_quota_family(m_raw), "",
                                            inp + cw, cache, out, int(task != last_metered_task), cw, label))
                last_metered_task = task
        return out

    try:
        for line in log_lines(rollout):
            try:
                obj = _log_record(line)
            except Exception:
                continue
            ts = parse_iso_ts(obj.get("timestamp"))
            typ = obj.get("type")
            pl = obj.get("payload") or {}
            if not saw_user_prompt:
                user_text = _codex_user_text(typ, pl)
                if not is_codex_injected_user_message(user_text):
                    saw_user_prompt = True
                    prompt_title, prompt_title_explicit = extract_prompt_title_info(user_text)
            if typ == "turn_context":
                if pl.get("model"):
                    model = str(pl["model"])
                if pl.get("effort"):
                    effort = str(pl["effort"])
                if ts and (last_req_ts is None or ts >= last_req_ts):
                    last_req_ts = ts
            elif typ == "event_msg":
                ev_type = str(pl.get("type") or "")
                if ev_type == "task_started":
                    task_serial += 1
                    last_req_ts = ts
                    last_task_event = "task_started"
                elif ev_type in ("task_complete", "turn_aborted", "error"):
                    last_task_event = ev_type
                    ms = finite_number(pl.get("time_to_first_token_ms"), non_negative=True)
                    if ms is not None:
                        first_tokens.append(ms / 1000)
                elif ev_type == "token_count" and not saw_modern:
                    info = pl.get("info") or {}
                    tu_leg = info.get("total_token_usage") or {}
                    lu_leg = info.get("last_token_usage") or {}
                    sig = (
                        int(tu_leg.get("input_tokens") or 0),
                        int(tu_leg.get("cached_input_tokens") or 0),
                        int(tu_leg.get("output_tokens") or 0),
                        int(tu_leg.get("cache_write_input_tokens") or 0),
                        int(tu_leg.get("reasoning_output_tokens") or 0),
                    )
                    if any(sig) and sig != last_legacy_tot_sig:
                        last_legacy_tot_sig = sig
                        legacy_tc_list.append((ts or mtime, model, effort, lu_leg, task_serial))
            elif typ == "response_item" and pl.get("type") in (
                "custom_tool_call_output",
                "function_call_output",
            ):
                last_req_ts = ts
            elif typ == "token_usage_record":
                saw_modern = True
                c_out = _record_usage(ts or mtime, model, effort, pl.get("usage") or {}, task_serial)
                if ts and last_req_ts and ts > last_req_ts and c_out > 0:
                    gen_calls += 1
                    gen_out += c_out
                    gen_dur += ts - last_req_ts
                    last_req_ts = ts
    except Exception:
        return None

    if legacy_tc_list and not saw_modern:
        for usage in legacy_tc_list:
            _record_usage(*usage)
    if not task_serial:
        # Without task boundaries, each metered event is the available turn proxy.
        cost_events = [event._replace(turns=1) for event in cost_events]
    uncached = max(0, tot_in - tot_cache - tot_cw)
    if tot_cost <= 0.0 and (uncached > 0 or tot_cache > 0 or tot_out > 0):
        tot_cost = calc_call_cost(model, uncached, tot_cache, tot_out, tot_cw, calls=max(1, calls), event_ts=mtime)
        if tot_cost > 0:
            label = _add_pm(model, effort, tot_in, uncached, tot_cache, tot_out, tot_cost)
            cost_events = [CostEvent(round(mtime, 3), round(tot_cost, 8), model_quota_family(model), "",
                            uncached + tot_cw, tot_cache, tot_out, max(1, calls), tot_cw, label)]
    hit_pct = (tot_cache * 100.0 / tot_in) if tot_in > 0 else None
    think, resp = split(tot_out, tot_think if split_ok else None)
    m_disp = f"{model} ({effort})" if effort else model
    res = {
        "model": m_disp,
        "calls": calls,
        "prompt": tot_in,
        "in": uncached,
        "cache_write": tot_cw,
        "cache": tot_cache,
        "hit_pct": hit_pct,
        "out": tot_out,
        "think": think,
        "resp": resp,
        **speed("request", gen_out, gen_dur, gen_calls),
        "ttft": sum(first_tokens)/len(first_tokens) if first_tokens else None, "ttft_calls": len(first_tokens), "ttft_kind": "turn",
        "cost_source": "unmatched_estimate" if any(estimate_source(pm["model"]) == "unmatched_estimate" for pm in per_model_map.values()) else estimate_source(model),
        "cost": tot_cost,
        "cost_events": cost_events,
        "per_model": list(per_model_map.values()),
        "last_task_event": last_task_event,
        "prompt_title": prompt_title,
        "prompt_title_explicit": prompt_title_explicit,
        "mtime": mtime,
    }
    return res
