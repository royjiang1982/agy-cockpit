"""Dispatch policy validation, capability probing, and route selection."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import dispatch_models as dm
import dispatch_policy as dp


class DispatchFixture(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.policy_path = self.root / "dispatch-policy.json"
        self.state_path = self.root / "view_state.json"
        self.codex_cache = self.root / "codex_models.json"
        self.grok_cache = self.root / "grok_models.json"
        self.agy_state = self.root / "agy_state.json"
        stack.enter_context(patch.dict(os.environ, {
            "HOME": str(self.root), "SA_DISPATCH_POLICY_PATH": "", "SA_RUNTIME_BIN": "",
        }))
        # These paths were bound at import time, before redirecting HOME.
        stack.enter_context(patch.multiple(dp, STATE_PATH=self.state_path,
                                           _CLI_BIN_DIRS=(), _EXTRA_WRAPPER_DIRS=()))
        stack.enter_context(patch.object(dp.shutil, "which", return_value=None))
        stack.enter_context(patch.multiple(
            dm, _CODEX_CACHE=self.codex_cache, _DEFAULT_CODEX_CACHE=self.codex_cache,
            _GROK_CACHE=self.grok_cache, _AGY_STATE=self.agy_state, _FACTORY_CACHE_DIR=self.root / "factory",
            _FILE_CACHE={}, _CODEX_RPC_CACHE=None,
        ))
        # Model discovery also has system-wide fallback locations and can launch app-server.
        stack.enter_context(patch.object(dm, "_find_codex_bin", return_value=None))


class DispatchPolicyTests(DispatchFixture):
    def test_panel_expert_names_are_optional_normalized_and_panel_only(self):
        p = dp.default_policy()
        named, blank, unnamed = p["roles"]["panel"]["seats"]
        named["expert"], blank["expert"] = "  架构评审  ", " \t "
        self.assertEqual([s.get("expert") for s in dp.save_policy(p, expected_revision=1)["roles"]["panel"]["seats"]],
                         ["架构评审", None, None])
        self.assertEqual(named["expert"], "  架构评审  ")
        for bad in (None, 3, "x" * 41, "bad\x7fname", "bad\u2028name", "bad\n"):
            blank["expert"] = bad
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "panel expert"):
                dp.validate_policy(p)
        blank["expert"] = " 架构评审"
        with self.assertRaisesRegex(ValueError, "duplicate panel expert"):
            dp.validate_policy(p)
        blank["expert"], unnamed["expert"] = "A" * 40, "a" * 40
        dp.validate_policy(p)  # Exact, case-sensitive names.
        for target in (p["roles"]["scout"]["primary"], dp._target("pi", "test")):
            with self.subTest(target=target):
                p["fallbacks"]["codex:test"] = [target]
                target["expert"] = ""
                with self.assertRaisesRegex(ValueError, "policy fields"):
                    dp.validate_policy(p)
                del target["expert"]

    def test_named_seat_selection_and_fallbacks_preserve_original_order(self):
        p = dp.default_policy()
        p["roles"]["panel"]["seats"] = [
            dp._target("agy", "pro", channel="invoke_subagent", enabled=False, expert="停用"),
            dp._target("pi", "test-pi", expert="架构"),
            dp._target("codex", "test-codex", expert="测试"),
        ]
        p["fallbacks"]["pi:test-pi"] = [dp._target("agy", "pro", channel="invoke_subagent")]
        caps = {"available_engines": []}
        panel = dp.resolve_role("panel", p, caps)
        self.assertEqual([(s["order"], s["expert"], s["reason"]) for s in panel["seats"]],
                         [(2, "架构", "fallback"), (3, "测试", "builtin_fallback")])
        self.assertEqual(panel["seats"][0], dp.resolve_role("panel", p, caps, expert=" 架构 "))
        self.assertEqual(panel["seats"][1], dp.resolve_role("panel", p, caps, seat=3))
        self.assertEqual(panel["seats"][1]["skipped"][0]["expert"], "测试")
        counted = dp.resolve_role("panel", p, caps, count=2)
        self.assertEqual(counted["skipped_seats"][0]["expert"], "测试")
        self.assertEqual(counted["seats"][1]["order"], 4)
        for selector, message in (
            (dict(expert="停用"), "disabled"), (dict(seat=1), "disabled"),
            (dict(expert="未知"), "not found"), (dict(seat=4), "not found"),
            (dict(expert="架构", seat=2), "mutually exclusive"),
            (dict(seat=True), "positive integer"),
        ):
            with self.subTest(selector=selector), self.assertRaisesRegex(ValueError, message):
                dp.resolve_role("panel", p, caps, **selector)

    def test_environment_policy_path_applies_to_load_save_reset_and_resolve(self):
        override = self.policy_path.with_name("custom.json")
        with patch.dict(os.environ, {"SA_DISPATCH_POLICY_PATH": str(override)}):
            self.assertFalse(dp.load_policy()["exists"])
            disabled = dict(dp.default_policy(), enabled=False)
            self.assertEqual(dp.save_policy(disabled, expected_revision=1)["revision"], 2)
            self.assertEqual(dp.resolve_role("scout")["mode"], "disabled")
            self.assertEqual(dp.resolve_all()["panel"]["mode"], "disabled")
            self.assertFalse(dp.load_policy(self.policy_path)["exists"])
            dp.save_policy(dp.default_policy(), expected_revision=1, policy_path=self.policy_path)
            self.assertFalse(dp.load_policy()["policy"]["enabled"])
            self.assertEqual(dp.reset_policy(expected_revision=2)["revision"], 3)
        self.assertEqual(dp.load_policy()["policy"]["revision"], 2)
        self.assertEqual(dp.load_policy(override)["policy"]["revision"], 3)

    def test_defaults_and_immutable_role_permissions(self):
        p = dp.default_policy()
        self.assertEqual(p["fallbacks"], {})
        self.assertEqual(dp.validate_policy(p), p)
        self.assertEqual({k: v["read_only"] for k, v in p["roles"].items()}, dp.ROLE_READ_ONLY)
        del p["roles"]["scout"]["read_only"]  # The v2 design's original JSON omitted this derived field.
        self.assertIs(dp.validate_policy(p)["roles"]["scout"]["read_only"], True)
        for value in (False, 1, "true", None):
            with self.subTest(value=value):
                p["roles"]["scout"]["read_only"] = value
                with self.assertRaises(ValueError):
                    dp.validate_policy(p)

    def test_legacy_policy_is_normalized_on_read_and_migrated_on_save(self):
        policy = dict(dp.default_policy(), revision=3, codex_fast=False)
        policy["roles"]["deep"]["primary"] = dp._target("codex", "gpt-6.2-sol")
        native = dp._target("agy", "inherit", channel="invoke_subagent")
        swarm = dp._target("agy", "neon", channel="swarm")
        policy["fallbacks"] = {"codex:sol": [swarm, native], "agy:opus": []}
        droid = dp._target("droid", "sol", "same", enabled=True)
        legacy = dict(policy, quota_fallback=dict(enabled=True, threshold_pct=5), fallbacks={
            **policy["fallbacks"], "codex:gpt-6.2-sol": [droid],
            "codex:sol": [swarm, dict(droid, enabled=False), native],
        })
        raw = json.dumps(legacy)
        self.policy_path.write_text(raw)
        self.assertEqual(dp.load_policy(self.policy_path),
                         dict(policy=policy, exists=True, degraded=False, read_only_warning=None))
        route = dp.resolve_role("deep", capabilities={"available_engines": ["droid"]}, policy_path=self.policy_path)
        self.assertEqual((route["engine"], route["model"], route["reason"]), ("agy", "inherit", "fallback"))
        self.assertEqual(self.policy_path.read_text(), raw)
        saved = dp.save_policy(legacy, expected_revision=3, policy_path=self.policy_path)
        self.assertEqual(saved, dict(policy, revision=4))
        self.assertEqual(json.loads(self.policy_path.read_text()), saved)

    def test_schema_is_an_allowlist_at_every_level(self):
        for location, key, value in [
            ((), "command", "echo anything"), ((), "enabled", 1), ((), "revision", True),
            ((), "schema_version", True), (("roles",), "other", {}),
            (("roles", "expert"), "command_template", "literal"), (("roles", "panel"), "seats", {}),
            (("roles", "scout", "primary"), "path", "/tmp/anything"),
            (("roles", "scout", "primary"), "engine", "custom"),
            (("roles", "scout", "primary"), "channel", "shell"),
            (("roles", "scout", "primary"), "effort", "highest"),
            (("roles", "scout", "primary"), "model", "flash_lite"),
            (("roles", "panel", "seats", 0), "enabled", "false"),
            (("fallbacks",), "unknown:model", []),
        ]:
            with self.subTest(location=location, key=key, value=value):
                p = dp.default_policy()
                obj = p
                for segment in location:
                    obj = obj[segment]
                obj[key] = value
                with self.assertRaises(ValueError):
                    dp.validate_policy(p)

    def test_model_safety(self):
        p = dp.default_policy()
        p["roles"]["scout"]["primary"] = target = dp._target("agy", "hydrogen")
        for model in ("x; y", "x & y", "x|y", "x`foo`", "x$(foo)", "x\x00", "x\n", "x\rfoo",
                      "x/../z", "/bin/bash", "usr/bin/bash", "x --model y", "x > y", "x(y)",
                      "x" * 82, "x\\path", "https://host/model"):
            with self.subTest(model=model):
                target["model"] = model
                with self.assertRaises(ValueError):
                    dp.validate_policy(p)
        for model in ("provider/model-v1:alpha", "Gemini 4 Pro (High)", "gpt-6.2-sol", "x" * 81):
            target["model"] = model
            dp.validate_policy(p)
        for effort in ("low", "medium", "high", "xhigh", "max", "ultra"):
            target["effort"] = effort
            dp.validate_policy(p)

    def test_corrupted_policy_stops_single_and_all_routes_without_probing(self):
        self.policy_path.write_text("{")
        warning = dp.load_policy(self.policy_path)["read_only_warning"]
        stopped = dict(mode="degraded", channel="direct", read_only=True, degraded=True,
                       reason="policy_corrupted", warning=warning)
        with patch.object(dp, "probe_capabilities") as probe:
            self.assertEqual(dp.resolve_role("expert", read_only=True), stopped)
            self.assertEqual(dp.resolve_all(policy_path=self.policy_path), {
                role: dict(stopped, read_only=read_only) for role, read_only in dp.ROLE_READ_ONLY.items()
            })
            probe.assert_not_called()

    def test_missing_policy_uses_native_primaries_without_cli(self):
        caps = dp.probe_capabilities()
        self.assertEqual(caps["available_engines"], [])
        all_roles = dp.resolve_all(capabilities=caps, policy_path=self.policy_path)
        for role, model in {"scout": "flash", "standard": "inherit", "deep": "inherit", "expert": "inherit"}.items():
            selected = all_roles[role]
            self.assertEqual((selected["type"], selected["model"]), ("self", model))
            self.assertIs(selected["read_only"], role == "scout")
            self.assertEqual((selected["channel"], selected["engine"], selected["effort"], selected["reason"]),
                             ("invoke_subagent", "agy", "", "primary"))
        self.assertTrue(all_roles["panel"]["blind_isolated"])
        self.assertEqual(all_roles["panel"]["channel"], "invoke_subagent")
        self.assertIs(all_roles["panel"]["read_only"], True)
        self.assertEqual([(s["engine"], s["type"], s["model"], s["effort"], s["reason"]) for s in all_roles["panel"]["seats"]],
                         [("agy", "self", model, "", "primary") for model in ("pro", "inherit", "flash")])
        for seat in all_roles["panel"]["seats"]:
            self.assertIs(seat["read_only"], True)
        self.assertFalse(self.policy_path.exists())
        dp_off = dict(dp.default_policy(), enabled=False)
        self.assertEqual(dp.resolve_role("scout", dp_off, caps),
                         {"mode": "disabled", "channel": "direct", "reason": "dispatch_disabled"})

    def test_disabled_or_unavailable_cli_skips_model_resolution(self):
        p = dp.default_policy()
        p["roles"]["deep"]["primary"] = dp._target("codex", "sol", "high")
        p["fallbacks"]["codex:sol"] = [dp._target("grok", "grok", "same"),
                                       dp._target("agy", "inherit", channel="invoke_subagent")]
        for external_enabled, engines, reason in (
            (False, ["codex", "grok"], "external_disabled"),
            (True, [], "cli_unavailable"),
        ):
            with self.subTest(reason=reason), patch.object(dp.dispatch_models, "resolve_model_id") as resolve:
                p["external_enabled"] = external_enabled
                route = dp.resolve_role("deep", p, {"available_engines": engines})
                resolve.assert_not_called()
                self.assertEqual((route["channel"], route["model"], route["reason"]),
                                 ("invoke_subagent", "inherit", "fallback"))
                self.assertEqual([(item["engine"], item["reason"]) for item in route["skipped"]],
                                 [("codex", reason), ("grok", reason)])

    def test_unvalidated_in_memory_policy_cannot_fall_back_to_droid(self):
        p = dp.default_policy()
        p["roles"]["deep"]["primary"] = dp._target("codex", "sol")
        p["fallbacks"]["codex:sol"] = [dp._target("droid", "sol"),
                                       dp._target("agy", "inherit", channel="invoke_subagent")]
        route = dp.resolve_role("deep", p, {"available_engines": ["droid"]})
        self.assertEqual((route["engine"], route["model"], route["reason"]), ("agy", "inherit", "fallback"))
        self.assertTrue(all(item["engine"] != "droid" for item in route["fallbacks"]))

    def test_panel_fills_orders_after_both_skipped_and_selected_seats(self):
        p = dp.default_policy()
        local = dp._target("agy", "inherit", channel="invoke_subagent")
        p["roles"]["panel"]["seats"] = [local, dp._target("agy", "hydrogen"), dp._target("droid", "sol")]
        base = p["roles"]["panel"]["seats"]
        for config, seats, skipped in ((base, [1, 4, 5], [2, 3]), (base[1:] + base[:1], [3, 4, 5], [1, 2])):
            p["roles"]["panel"]["seats"] = config
            route = dp.resolve_role("panel", p, {"available_engines": []}, count=3)
            self.assertEqual([seat["order"] for seat in route["seats"]], seats)
            self.assertEqual([seat["order"] for seat in route["skipped_seats"]], skipped)
            self.assertTrue(all(seat["reason"] == "builtin_fallback" for seat in route["seats"][1:]))

    def test_allow_swarm_does_not_add_implicit_fallbacks_to_other_roles(self):
        p = dict(dp.default_policy(), external_enabled=False, allow_swarm=True)
        p["roles"]["panel"]["seats"] = [dp._target("agy", "neon", "medium", channel="swarm")]
        dp.validate_policy(p)
        for role in ("deep", "expert"):
            p["roles"][role]["primary"] = dp._target("agy", "hydrogen", "high")
        routes = dp.resolve_all(p, {"available_engines": ["agy"]}, state_path=self.state_path)
        for role in ("deep", "expert"):
            route = routes[role]
            self.assertEqual((route["channel"], route["type"], route["model"], route["reason"]),
                             ("invoke_subagent", "self", "pro", "builtin_fallback"))
            self.assertEqual(route["fallbacks"], [])
        seat, = routes["panel"]["seats"]
        self.assertEqual((seat["channel"], seat["model"], seat["read_only"]), ("swarm", "gemini-4-neon-medium", True))
        p["allow_swarm"] = False
        routes = dp.resolve_role("panel", p, {"available_engines": []}, state_path=self.state_path)
        self.assertEqual(routes["seats"][0]["skipped"][0]["reason"], "swarm_disabled")
        blind = dp.resolve_role("panel", p, {"available_engines": []}, count=1, blind=True)
        self.assertEqual(blind["skipped_seats"][0]["skipped"], routes["seats"][0]["skipped"])
        self.assertEqual(blind["seats"][0]["reason"], "builtin_fallback")

    def test_read_only_expert_uses_explicit_swarm_and_keeps_entire_chain_read_only(self):
        p = dict(dp.default_policy(), allow_swarm=True)
        caps = {"available_engines": ["grok"]}
        expert = p["roles"]["expert"]
        swarm = dp._target("agy", "neon", "xhigh", channel="swarm")
        exact_swarm = dp._target("agy", "Gemini 4 Neon (High)", channel="swarm")
        cli = dp._target("grok", "grok-4.7", "high")
        native = dp._target("agy", "inherit", channel="invoke_subagent")
        p["fallbacks"]["grok:grok-4.7"] = [exact_swarm, native]
        p["fallbacks"][f"agy:{swarm['model']}"] = [native]
        self.state_path.write_text(json.dumps({"dynamic_models": {"1": ["Gemini 4.5 Neon"]}}))
        native_routes = [("invoke_subagent", "self")] * 2
        for primary, prefix, model, effort in (
            (cli, [("cli", None)], "Gemini 4 Neon (High)", ""),
            (swarm, [], "gemini-4.5-neon-xhigh", "xhigh"),
        ):
            with self.subTest(primary=primary["channel"]):
                expert["primary"] = primary
                resolved = dp.resolve_role("expert", p, caps, state_path=self.state_path, read_only=True)
                chain = [resolved, *resolved["fallbacks"]]
                self.assertTrue(all(item["read_only"] for item in chain))
                self.assertEqual([(item["channel"], item.get("type")) for item in chain],
                                 [*prefix, ("swarm", None), *native_routes])
                selected = chain[len(prefix)]
                self.assertEqual((selected["model"], selected["effort"]), (model, effort))
                self.assertIs(selected["requires_model_check"], True)
                self.assertEqual(resolved["skipped"], [])

    def test_panel_isolation_depends_on_selected_swarm_count(self):
        p = dict(dp.default_policy(), allow_swarm=True)
        panel = p["roles"]["panel"]
        swarm = dp._target("agy", "neon", "high", channel="swarm")
        panel["seats"] = [dp._target("agy", "inherit", channel="invoke_subagent"),
                          dict(swarm, enabled=False), swarm, dp._target("grok", "grok")]
        p["fallbacks"]["agy:inherit"] = [swarm]
        p["fallbacks"]["grok:grok"] = [dp._target("agy", "opus", "max", channel="swarm")]
        caps = {"available_engines": []}
        concurrent = (True, "independent_concurrent_call", None)
        single = (True, "single_swarm_seat", "single")
        serial = (True, "serial_swarm_kill", "serial")
        shared = (False, "shared_swarm_board", None)
        for source, route in (
            ("resolve_role", dp.resolve_role("panel", p, caps, state_path=self.state_path)),
            ("resolve_all", dp.resolve_all(p, caps, state_path=self.state_path)["panel"]),
        ):
            with self.subTest(source=source):
                self.assertEqual((route["blind_isolated"], route["swarm_execution"]), (True, "serial"))

        for blind, count, swarm_meta, reason, execution in (
            (True, 1, [], "panel_seats", None),
            (True, 2, [single], "panel_seats", None),
            (False, 2, [single], "panel_seats", None),
            (True, 3, [serial, serial], "panel_seats", "serial"),
            (False, None, [shared, shared], "shared_swarm_board", None),
        ):
            with self.subTest(blind=blind, count=count):
                result = dp.resolve_role("panel", p, caps, state_path=self.state_path, blind=blind, count=count)
                self.assertEqual((result["blind_isolated"], result["reason"], result.get("swarm_execution")),
                                 (reason == "panel_seats", reason, execution))
                self.assertEqual([(s["blind_isolated"], s["blind_reason"], s.get("swarm_execution"))
                                  for s in result["seats"]], [concurrent, *swarm_meta])
                self.assertEqual([s["channel"] for s in result["seats"]], ["invoke_subagent"] + ["swarm"] * len(swarm_meta))
                self.assertEqual(result["seats"][0]["fallbacks"][0]["channel"], "swarm")
                self.assertEqual([s["order"] for s in result["seats"]], [1, 3, 4][:len(swarm_meta) + 1])
        panel["seats"] = []
        empty = dp.resolve_role("panel", p, caps, blind=True)
        self.assertEqual(empty["seats"], [])
        self.assertEqual((empty["blind_isolated"], empty["reason"]), (False, "no_enabled_seats"))

    def test_codex_fallback_inherits_source_effort_even_when_primary_is_unavailable(self):
        p = dp.default_policy()
        p["fallbacks"]["codex:sol"] = [dp._target("grok", "grok", "same")]
        for effort, expected in (("", "high"), ("xhigh", "xhigh")):
            with self.subTest(effort=effort):
                p["roles"]["deep"]["primary"] = dp._target("codex", "sol", effort)
                resolved = dp.resolve_role("deep", p, {"available_engines": ["grok"]})
                self.assertEqual((resolved["engine"], resolved["effort"], resolved["reason"]),
                                 ("grok", expected, "fallback"))

    def test_routing_ignores_quota_but_preserves_ordered_enabled_fallbacks(self):
        depleted = dict(pct=0, fresh=True)
        for engine, model in (("agy", "opus"), ("codex", "sol")):
            with self.subTest(engine=engine):
                p = dp.default_policy()
                p["roles"]["deep"]["primary"] = dp._target(engine, model, "high")
                p["fallbacks"][f"{engine}:{model}"] = [
                    dp._target("grok", "disabled", "same", enabled=False),
                    dp._target("grok", "first", "same", enabled=True),
                    dp._target("grok", "second", "low", enabled=True),
                ]
                caps = dict(available_engines=[engine, "grok"], quota={"codex": depleted}, agy_quota={"3p": depleted})
                route = dp.resolve_role("deep", p, caps)
                self.assertEqual((route["engine"], route["reason"]), (engine, "primary"))
                route = dp.resolve_role("deep", p, dict(caps, available_engines=["grok"]))
                self.assertEqual((route["engine"], route["model"], route["effort"], route["reason"]),
                                 ("grok", "first", "high", "fallback"))
                self.assertEqual(route["fallbacks"][0]["model"], "second")
                self.assertEqual([item["reason"] for item in route["skipped"]],
                                 ["cli_unavailable", "candidate_disabled"])

    def test_wrapper_requires_executable_cli_and_is_not_discovered_with_empty_path(self):
        wrappers = self.root / "wrapper-bin"
        wrappers.mkdir()
        wrapper = wrappers / "sa-codex"
        wrapper.touch()
        wrapper.chmod(0o755)
        cli = self.root / "codex"

        # Restore the real lookup only here, with PATH and all bin directories in the fixture.
        with (
            patch.object(dp.shutil, "which", dp._REAL_WHICH),
            patch.object(dp, "_CLI_BIN_DIRS", (self.root,)),
        ):
            for path in (wrappers, self.root / "empty-path"):
                with self.subTest(path=path.name), patch.dict(
                    os.environ, {"PATH": str(path), "SA_RUNTIME_BIN": str(wrappers)}
                ):
                    cli.unlink(missing_ok=True)
                    self.assertEqual(dp.probe_capabilities()["available_engines"], [])
                    cli.touch()
                    cli.chmod(0o644)
                    self.assertEqual(dp.probe_capabilities()["available_engines"], [])
                    cli.chmod(0o755)
                    self.assertEqual(dp.probe_capabilities()["available_engines"], ["codex"])
            with patch.dict(os.environ, {"PATH": "", "SA_RUNTIME_BIN": str(wrappers)}):
                self.assertEqual(dp.probe_capabilities()["available_engines"], [])


    def test_panel_ordered_count_skips_unavailable_seats_and_backfills(self):
        p = dp.default_policy()
        p["roles"]["panel"]["seats"] = [
            dp._target("codex", "gpt-6.2-astra", "xhigh", enabled=True),
            dp._target("agy", "gemini-4-neon-xhigh", "xhigh", enabled=True),
            dp._target("agy", "claude-opus-5-5-high", "high", enabled=True),
            dp._target("grok", "grok-4.7", "xhigh", enabled=True),
        ]
        p["fallbacks"]["codex:astra"] = []  # Force seat #1 to be skipped when codex is unavailable
        caps = {"available_engines": ["agy", "grok"]}
        one = dp.resolve_role("panel", p, caps, count=1)
        self.assertEqual([(s["order"], s["engine"], s["model"]) for s in one["seats"]],
                         [(2, "agy", "gemini-4-neon-xhigh")])
        self.assertEqual(one["skipped_seats"][0]["order"], 1)
        two = dp.resolve_role("panel", p, caps, count=2)
        self.assertEqual([(s["order"], s["engine"], s["model"]) for s in two["seats"]],
                         [(2, "agy", "gemini-4-neon-xhigh"), (3, "agy", "claude-opus-5-5-high")])
        four = dp.resolve_role("panel", p, caps, count=4)
        self.assertEqual(len(four["seats"]), 4)
        self.assertEqual([(s["order"], s["channel"], s["engine"], s["model"]) for s in four["seats"]],
                         [(2, "cli", "agy", "gemini-4-neon-xhigh"), (3, "cli", "agy", "claude-opus-5-5-high"),
                          (4, "cli", "grok", "grok-4.7"), (5, "invoke_subagent", "agy", "flash")])
        self.assertEqual(len(dp.resolve_role("panel", p, caps, count=12)["seats"]), 12)
        for invalid in (0, 13, 2.0, True):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                dp.resolve_role("panel", p, caps, count=invalid)
