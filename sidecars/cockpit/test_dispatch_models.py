"""Model discovery, fallback keys, and the standalone dispatch resolver."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
from threading import Event
from unittest.mock import Mock, patch

import dispatch_models as dm
import dispatch_policy as dp
import rpc_quota
from agent_runtime import cli_wrappers
from test_dispatch_policy import DispatchFixture


RESOLVER = Path(__file__).resolve().parents[2] / "skills/cockpit-dispatch/scripts/resolve.py"


class DispatchModelsTests(DispatchFixture):
    def resolve_cli(self, *args):
        cmd = [sys.executable, "-IB", str(RESOLVER), "--policy-path", str(self.policy_path),
               "--state-path", str(self.state_path)]
        return subprocess.run([*cmd, *args], cwd=self.root, env=dict(os.environ, PATH=""),
                              capture_output=True, text=True, timeout=10)

    def assert_cli_usage_error(self, args, message):
        # Exercise the actual entry point; malformed arguments need no new interpreter.
        stderr = StringIO()
        with (
            patch.object(sys, "argv", [str(RESOLVER), *args]),
            patch.object(sys, "path", sys.path.copy()),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as exit_status,
        ):
            runpy.run_path(str(RESOLVER), run_name="__main__")
        self.assertEqual(exit_status.exception.code, 2)
        self.assertIn(message, stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_cli_subprocess_works_from_unrelated_cwd_with_empty_path(self):
        for action in (("--all",), ("--capabilities",), ("--role", "scout")):
            with self.subTest(action=action):
                child = self.resolve_cli(*action)
                self.assertEqual(child.returncode, 0, child.stderr)
                body = json.loads(child.stdout)
                if action[0] == "--all":
                    self.assertEqual(set(body), set(dp.ROLE_READ_ONLY))
                    self.assertEqual((body["deep"]["channel"], body["deep"]["reason"]), ("invoke_subagent", "primary"))
                elif action[0] == "--capabilities":
                    self.assertEqual(body["available_engines"], [])
                else:
                    self.assertEqual(body["type"], "self")
                    self.assertIs(body["read_only"], True)

    def test_cli_templates_in_roles_fallbacks_and_panel_match_wrappers(self):
        templates = {
            "agy": ("--model", None, "--conversation"),
            "codex": ("-m", "--effort", "resume"),
            "droid": ("-m", "-r", "-s"),
            "grok": ("-m", "--effort", "-r"),
            "pi": ("-m", "--thinking", "--session"),
        }
        model = "fixture-model"
        targets = [dp._target(engine, model, effort) for engine in templates for effort in ("", "low")]
        policy = dp.default_policy()
        policy["roles"]["scout"]["primary"] = targets[0]
        policy["roles"]["panel"]["seats"] = targets
        fallback = dp._target("grok", "fallback-model", "medium")
        policy["fallbacks"] = {f"agy:{model}": [fallback]}
        self.policy_path.write_text(json.dumps(policy))
        with patch.object(sys, "path", sys.path.copy()):
            main = runpy.run_path(str(RESOLVER))["main"]

        def resolve(*action):
            stdout = StringIO()
            with (
                patch.object(dp, "probe_capabilities", return_value={"available_engines": list(templates)}),
                redirect_stdout(stdout),
            ):
                main(["--policy-path", str(self.policy_path), "--state-path", str(self.state_path), *action])
            return json.loads(stdout.getvalue())

        routes = resolve("--all")
        scout = resolve("--role", "scout")
        self.assertEqual(scout, routes["scout"])
        panel = routes["panel"]
        self.assertEqual(panel["channel"], "cli")
        for field in ("cli_args", "resume_flag"):
            self.assertNotIn(field, panel)  # The panel itself is not an engine route.
            self.assertNotIn(field, scout["fallbacks"][-1])  # Built-in fallback.
        expected_targets = [targets[0], fallback, *targets]
        actual_routes = [scout, scout["fallbacks"][0], *panel["seats"]]
        self.assertEqual(len(expected_targets), len(actual_routes))
        for target, route in zip(expected_targets, actual_routes):
            engine, model, effort = (target[key] for key in ("engine", "model", "effort"))
            with self.subTest(engine=engine, model=model, effort=effort):
                model_flag, effort_flag, resume_flag = templates[engine]
                expected_args = [f"sa-{engine}", model_flag, model]
                if effort_flag and effort:
                    expected_args.extend([effort_flag, effort])
                self.assertEqual(route["cli_args"], expected_args)
                self.assertEqual(route["resume_flag"], resume_flag)
                argv = [*route["cli_args"][1:], route["resume_flag"], "session-id", "--prompt=--literal\ntask"]
                with patch.object(cli_wrappers, "run_subagent_client") as client:
                    cli_wrappers.run_cli(engine, "test", argv)
                client.assert_called_once()
                request = client.call_args.kwargs
                self.assertEqual((request["model"], request["session_id"], request["prompt"]),
                                 (model, "session-id", "--literal\ntask"))
                if effort_flag and effort:
                    self.assertEqual(request["effort"], effort)

    def test_cli_read_only_and_blind_flags(self):
        p = dict(dp.default_policy(), allow_swarm=True)
        neon = dp._target("agy", "neon", "high", channel="swarm")
        opus = dp._target("agy", "opus", "max", channel="swarm")
        p["roles"]["expert"]["primary"] = neon
        p["roles"]["panel"]["seats"] = [neon, opus]
        self.policy_path.write_text(json.dumps(p))
        expert = self.resolve_cli("--role", "expert", "--read-only")
        self.assertEqual(expert.returncode, 0, expert.stderr)
        route = json.loads(expert.stdout)
        self.assertEqual((route["channel"], route["model"]), ("swarm", "gemini-4-neon-high"))
        self.assertIs(route["read_only"], True)
        for flags, expected in (
            ((), (True, "panel_seats", "serial")),
            (("--blind", "--count", "2"), (True, "panel_seats", "serial")),
            (("--no-blind",), (False, "shared_swarm_board", None)),
        ):
            with self.subTest(flags=flags):
                panel = self.resolve_cli("--role", "panel", *flags)
                self.assertEqual(panel.returncode, 0, panel.stderr)
                route = json.loads(panel.stdout)
                self.assertEqual((route["blind_isolated"], route["reason"], route.get("swarm_execution")), expected)
                self.assertEqual([(s["order"], s["channel"], s["read_only"]) for s in route["seats"]],
                                 [(1, "swarm", True), (2, "swarm", True)])

    def test_cli_rejects_misplaced_flags_and_unsupported_counts(self):
        for args, message in (
            (("--all", "--read-only"), "--read-only can only be used with --role"),
            (("--capabilities", "--read-only"), "--read-only can only be used with --role"),
            (("--all", "--blind"), "--blind can only be used with --role panel"),
            (("--role", "expert", "--blind"), "--blind can only be used with --role panel"),
            (("--role", "scout", "--no-blind"), "--no-blind can only be used with --role panel"),
            (("--role", "panel", "--blind", "--no-blind"), "not allowed with argument --blind"),
            (("--role", "scout", "--count", "1"), "--count can only be used with --role panel"),
            (("--role", "panel", "--count", "0"), "--count must be an integer from 1 to 12"),
            (("--role", "panel", "--count", "13"), "--count must be an integer from 1 to 12"),
            (("--all", "--expert", "reviewer"), "--expert and --seat can only be used with --role panel"),
            (("--role", "scout", "--seat", "1"), "can only be used with --role panel"),
            (("--role", "panel", "--seat", "1", "--expert", "reviewer"), "not allowed with argument --seat"),
            (("--role", "panel", "--seat", "0"), "panel seat must be a positive integer"),
            (("--role", "panel", "--expert", "unknown"), "panel expert 'unknown' not found"),
        ):
            with self.subTest(args=args):
                self.assert_cli_usage_error(args, message)

    def test_cli_panel_selectors_return_a_single_route(self):
        policy = dp.default_policy()
        policy["roles"]["panel"]["seats"][1]["expert"] = "架构"
        self.policy_path.write_text(json.dumps(policy))
        for selector in (("--expert", "架构"), ("--seat", "2")):
            with self.subTest(selector=selector):
                child = self.resolve_cli("--role", "panel", *selector)
                self.assertEqual(child.returncode, 0, child.stderr)
                route = json.loads(child.stdout)
                self.assertEqual((route["order"], route["expert"], route["channel"]), (2, "架构", "invoke_subagent"))
                self.assertNotIn("seats", route)

    def test_fallback_lookup_keys_keep_exact_and_concrete_ids_ahead_of_family(self):
        for engine, model, resolved, effort, ids in (
            ("agy", "hydrogen", "hydrogen", "high", ("hydrogen", "gemini-4-hydrogen-high")),
            ("droid", "sol", "sol", "", ("sol", "gpt-6.2-sol")),
            ("codex", "sol", "gpt-6.4-sol", "", ("sol", "gpt-6.4-sol")),
            ("codex", "gpt-6.1-sol", "gpt-6.1-sol", "", ("gpt-6.1-sol", "sol")),
            ("grok", "unknown", "unknown", "", ("unknown",)),
        ):
            with self.subTest(engine=engine, model=model, resolved=resolved):
                self.assertEqual(dm.fallback_lookup_keys(engine, model, resolved, effort),
                                 tuple(f"{engine}:{item}" for item in ids))

    def test_offline_agy_family_uses_effort_specific_fallback(self):
        p = dp.default_policy()
        p["roles"]["scout"]["primary"] = dp._target("agy", "hydrogen", "high")
        p["fallbacks"] = {"agy:gemini-4-hydrogen-high": [dp._target("agy", "pro", channel="invoke_subagent")]}
        route = dp.resolve_role("scout", dp.validate_policy(p), {"available_engines": []})
        self.assertEqual((route["model"], route["reason"]), ("pro", "fallback"))
        self.assertEqual(route["skipped"][0]["reason"], "cli_unavailable")

    def test_same_fallback_inherits_agy_effort(self):
        p = dp.default_policy()
        for model, effort, expected in (
            ("gemini-4-hydrogen-xhigh", "", "xhigh"),
            ("gemini-4-neon-xhigh", "same", "xhigh"),
            ("gemini-4-hydrogen-xhigh", "low", "low"),
            ("gemini-4-neon-low", "", "low"),
            ("gemini-4-neon", "", "medium"),
            ("neon", "", "medium"),
            ("flash", "", "high"),
            ("claude-sonnet-5-5", "", "high"),
            ("claude-opus-5-5", "off", "off"),
            ("custom-agy", "", ""),
        ):
            with self.subTest(model=model, effort=effort):
                p["fallbacks"] = {f"agy:{model}": [dp._target("grok", "fixture-model", "same")]}
                p["roles"]["scout"]["primary"] = dp._target("agy", model, effort)
                route = dp.resolve_role("scout", p, {"available_engines": ["grok"]})
                self.assertEqual((route["engine"], route["effort"], route["reason"]), ("grok", expected, "fallback"))

    def test_droid_primary_resolves_model_and_effort(self):
        self.codex_cache.write_text(json.dumps({"models": [{"slug": "gpt-6.4-sol"}]}))
        p = dp.default_policy()
        for effort, expected in (("same", "xhigh"), ("low", "low")):
            with self.subTest(effort=effort):
                p["roles"]["scout"]["primary"] = dp._target("droid", "sol", effort)
                route = dp.resolve_role("scout", dp.validate_policy(p), {"available_engines": ["droid"]})
                self.assertEqual((route["channel"], route["engine"], route["model"], route["effort"], route["reason"]),
                                 ("cli", "droid", "gpt-6.4-sol", expected, "primary"))

    def test_offline_droid_family_uses_concrete_fallback(self):
        p = dp.default_policy()
        p["roles"]["scout"]["primary"] = dp._target("droid", "sol")
        p["fallbacks"] = {"droid:gpt-6.2-sol": [dp._target("agy", "pro", "same", channel="invoke_subagent")]}
        route = dp.resolve_role("scout", dp.validate_policy(p), {"available_engines": []})
        self.assertEqual((route["model"], route["effort"], route["reason"]), ("pro", "xhigh", "fallback"))

    def test_explicit_codex_version_does_not_use_default_versions_fallback(self):
        p = dp.default_policy()
        p["roles"]["scout"]["primary"] = dp._target("codex", "gpt-6.1-sol", "high")
        p["fallbacks"] = {
            "codex:gpt-6.2-sol": [dp._target("agy", "pro", channel="invoke_subagent")],
            "codex:sol": [dp._target("agy", "inherit", channel="invoke_subagent")],
        }
        route = dp.resolve_role("scout", dp.validate_policy(p), {"available_engines": []})
        self.assertEqual((route["model"], route["reason"]), ("inherit", "fallback"))
        self.assertEqual(route["skipped"][0]["reason"], "cli_unavailable")

    def test_versionless_families_auto_resolve_to_latest_cached_models(self):
        self.codex_cache.write_text(json.dumps({"models": [{"slug": "gpt-6.2-astra"}, {"slug": "gpt-6.5-astra"}, {"slug": "gpt-6.4-sol"}]}))
        self.grok_cache.write_text(json.dumps({"models": {"grok-4.7": {}, "grok-5.1": {}, "grok-5.1-build-fast": {}}}))
        self.agy_state.write_text(json.dumps({"dynamic_models": {"1900": ["Gemini 4.5 Neon (High)"], "1901": ["Claude Opus 6.0"]}}))

        self.assertEqual(dm.resolve_model_id("codex", "astra"), "gpt-6.5-astra")
        self.assertEqual(dm.resolve_model_id("codex", "sol"), "gpt-6.4-sol")
        self.assertEqual(dm.resolve_model_id("grok", "grok"), "grok-5.1")
        self.assertEqual(dm.resolve_model_id("grok", "grok-fast"), "grok-5.1-build-fast")
        self.assertEqual(dm.resolve_model_id("agy", "neon", "high"), "gemini-4.5-neon-high")
        self.assertEqual(dm.resolve_model_id("agy", "opus", "max"), "claude-opus-6-0-max")
        self.assertEqual(dm.resolve_model_id("droid", "astra"), "gpt-6.5-astra")
        self.assertEqual(dm.resolve_model_id("codex", "gpt-6.2-sol"), "gpt-6.2-sol")
        p = dp.default_policy()
        p["roles"]["deep"]["primary"] = {"channel": "cli", "engine": "codex", "model": "sol", "effort": "high"}
        p["roles"]["standard"]["primary"] = {"channel": "cli", "engine": "agy", "model": "neon", "effort": "medium"}
        p["fallbacks"]["codex:sol"] = [dp._target("grok", "grok", "same", enabled=True)]
        caps = {"available_engines": ["agy", "codex", "grok"], "quota": {"codex": {"fresh": True, "pct": 0}}}
        self.assertEqual(dp.resolve_role("standard", p, caps)["model"], "gemini-4.5-neon-medium")
        deep = dp.resolve_role("deep", p, caps)
        self.assertEqual((deep["engine"], deep["model"], deep["effort"]), ("codex", "gpt-6.4-sol", "high"))
        deep_fb = dp.resolve_role("deep", p, {"available_engines": ["agy", "grok"]})
        self.assertEqual((deep_fb["engine"], deep_fb["model"], deep_fb["effort"]), ("grok", "grok-5.1", "high"))

    def test_codex_model_discovery_prefers_app_server_rpc_and_caches_failure(self):
        self.codex_cache.write_text(json.dumps({"models": [{"slug": "gpt-6.6-sol"}]}))
        with patch.object(dm, "_fetch_codex_models_rpc", return_value=["gpt-6.8-sol", "gpt-6.7-astra"]):
            self.assertEqual(dm.resolve_model_id("codex", "sol"), "gpt-6.8-sol")
            self.assertEqual(dm.resolve_model_id("codex", "astra"), "gpt-6.7-astra")
        with (
            patch.object(dm, "_find_codex_bin", return_value=str(self.root / "codex")),
            patch.object(dm.subprocess, "Popen", side_effect=OSError("boom")) as popen,
            patch.object(dm.time, "monotonic", return_value=1),
        ):
            for _ in range(2):
                self.assertEqual(dm.resolve_model_id("codex", "sol"), "gpt-6.6-sol")
            popen.assert_called_once()

    def test_shutdown_terminates_active_codex_model_discovery(self):
        requested = Event()
        children = []
        popen = subprocess.Popen

        def spawn(_command, **kwargs):
            proc = popen([sys.executable, "-IB", "-c", "import sys; sys.stdin.read()"],
                         **kwargs, env=dict(os.environ, HOME=str(self.root)))
            children.append(proc)
            stdin = proc.stdin

            def flush():
                stdin.flush()
                requested.set()

            proc.stdin = Mock(wraps=stdin)
            proc.stdin.flush.side_effect = flush
            return proc

        with (
            patch.object(dm, "_find_codex_bin", return_value=str(self.root / "codex")),
            patch.object(dm.subprocess, "Popen", side_effect=spawn),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            discovery = pool.submit(dm._fetch_codex_models_rpc, 20)
            try:
                self.assertTrue(requested.wait(8), "model probe did not send initialize")
                self.assertEqual(rpc_quota.active_probe_count(), 1)
                rpc_quota.pause_probes()
                rpc_quota.terminate_active_probes()
                self.assertIsNone(discovery.result(timeout=8))
                self.assertEqual(rpc_quota.active_probe_count(), 0)
                self.assertIsNotNone(children[0].poll())
            finally:
                rpc_quota.terminate_active_probes()
                rpc_quota.resume_probes()
