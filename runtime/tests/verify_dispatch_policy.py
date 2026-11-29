"""Offline contracts for the Codex Fast policy reader and CLI wrapper."""
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

from _runtime_fixture import RUNTIME as ROOT, isolated_env
sys.path.insert(0, str(ROOT.parent / "sidecars/cockpit"))
import dispatch_policy as cockpit
from agent_runtime import cli_wrappers, dispatch_policy_reader as reader

CODEX = str(ROOT / "bin/sa-codex")


class DispatchPolicyTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / "policy.json"
        self.mtime = 1_700_000_000_000_000_000
        env = isolated_env(work.name, {"SA_DISPATCH_POLICY_PATH": str(self.path)})
        sandbox = patch.dict(os.environ, env, clear=True)
        sandbox.start()
        self.addCleanup(sandbox.stop)

    def write_raw(self, value, *, tick=True):
        if tick:
            self.mtime += 1_000_000_000
        self.path.write_bytes(value)
        os.utime(self.path, ns=(self.mtime, self.mtime))

    def write(self, **fields):
        self.write_raw(json.dumps(dict(schema_version=1, **fields)).encode())

    def codex_tier(self, *flags):
        with patch.object(cli_wrappers, "run_subagent_client", return_value=0) as call, \
                patch.object(sys, "path", sys.path[:]), patch.object(sys, "argv", [CODEX, *flags, "task"]):
            self.assertEqual(runpy.run_path(CODEX)["main"](), 0)
            call.assert_called_once()
            return call.call_args.kwargs["service_tier"]

    def test_stat_cache_reloads_on_mtime_size_and_path(self):
        on = b'{"schema_version":1,"codex_fast":true }'
        off = b'{"schema_version":1,"codex_fast":false}'
        self.assertEqual(len(on), len(off))
        with patch.object(Path, "read_bytes", autospec=True, side_effect=Path.read_bytes) as reads, \
                patch.object(Path, "stat", autospec=True, side_effect=Path.stat) as stats:
            self.write_raw(on)
            self.assertIs(reader.read_codex_fast(), True)
            self.assertIs(reader.read_codex_fast(), True)
            self.assertEqual(stats.call_count, 2)
            self.assertEqual(reads.call_count, 1)
            self.write_raw(off)
            self.assertIs(reader.read_codex_fast(), False)
            self.write_raw(on + b" ", tick=False)
            self.assertIs(reader.read_codex_fast(), True)
            other = self.path.with_name("other.json")
            other.write_bytes(off + b" ")
            os.utime(other, ns=(self.mtime, self.mtime))
            with patch.dict(os.environ, SA_DISPATCH_POLICY_PATH=str(other)):
                self.assertIs(reader.read_codex_fast(), False)
            self.assertEqual(reads.call_count, 4)
        self.assertEqual(self.path.read_bytes(), on + b" ")
        self.path.unlink()
        self.assertIsNone(reader.read_codex_fast())

    def assert_unusable_policy(self):
        self.assertIsNone(reader.read_codex_fast())

    def test_default_path_and_unusable_files(self):
        with patch.dict(os.environ, SA_DISPATCH_POLICY_PATH=""):
            default = self.path.parent / ".gemini/antigravity/sidecar_data/statusline/dispatch-policy.json"
            self.assert_unusable_policy()
            default.parent.mkdir(parents=True)
            default.write_text('{"schema_version":1,"codex_fast":false}', encoding="utf-8")
            self.assertIs(reader.read_codex_fast(), False)
        for invalid in (b"{", b"\xff", b"[]", b"null", b'{"codex_fast":true,"n":NaN}',
                        b'{"schema_version":2,"codex_fast":false}'):
            self.write_raw(invalid)
            self.assert_unusable_policy()
            self.assertEqual(self.path.read_bytes(), invalid)
        self.write(codex_fast=True)
        with patch.object(Path, "read_bytes", side_effect=PermissionError):
            self.assert_unusable_policy()
        self.assertIs(reader.read_codex_fast(), True)
        with patch.object(Path, "stat", side_effect=PermissionError):
            self.assert_unusable_policy()

    def test_strict_schema_and_duplicate_keys_invalidate_entire_policy(self):
        for raw in (b'{"codex_fast":false}',
                    *(b'{"schema_version":' + version + b',"codex_fast":false}'
                      for version in (b"0", b"-1", b"true", b"1.0", b'"1"', b"2")),
                    b'{"schema_version":1,"schema_version":1,"codex_fast":false}',
                    b'{"schema_version":1,"codex_fast":false,"codex_fast":true}',
                    b'{"schema_version":1,"codex_fast":false,"roles":{"scout":{},"scout":{}}}'):
            with self.subTest(raw=raw):
                self.write_raw(raw)
                self.assert_unusable_policy()

    def test_reader_accepts_legacy_and_saved_v1_policy(self):
        policy = dict(cockpit.default_policy(), codex_fast=False)
        self.write_raw(json.dumps(dict(policy, quota_fallback=dict(enabled=True, threshold_pct=5))).encode())
        self.assertEqual(self.codex_tier(), "")
        cockpit.save_policy(dict(policy, codex_fast=True), expected_revision=policy["revision"])
        self.assertEqual(self.codex_tier(), "fast")

    def test_disabled_policy_preserves_default_codex_tier(self):
        for flag in (False, 0, "true", None):
            with self.subTest(enabled=flag):
                self.write(enabled=flag, codex_fast=False)
                self.assert_unusable_policy()
                self.assertEqual(self.codex_tier(), "fast")

    def test_non_boolean_codex_fast_is_ignored(self):
        for invalid in (0, 1, "false", None):
            with self.subTest(codex_fast=invalid):
                self.write(codex_fast=invalid)
                self.assert_unusable_policy()

    def test_codex_default_and_explicit_precedence(self):
        self.assertEqual(self.codex_tier(), "fast")
        self.write(codex_fast=False)
        self.assertEqual(self.codex_tier(), "")
        with patch.object(reader, "read_codex_fast", side_effect=AssertionError("unexpected policy read")):
            self.assertEqual(self.codex_tier("--fast"), "fast")
            self.assertEqual(self.codex_tier("--no-fast"), "")
            self.assertEqual(self.codex_tier("--service-tier", "FLEX"), "flex")
            self.assertEqual(self.codex_tier("--service-tier", ""), "")
            self.assertEqual(self.codex_tier("-c", 'service_tier="priority"'), "priority")
            self.assertEqual(self.codex_tier("-c", 'service_tier=""'), "")
        self.write(codex_fast=True)
        self.assertEqual(self.codex_tier(), "fast")
        self.assertEqual(self.codex_tier("--no-fast"), "")
        for invalid in (b"{", b'{"schema_version":2,"codex_fast":false}'):
            self.write_raw(invalid)
            self.assertEqual(self.codex_tier(), "fast")


if __name__ == "__main__":
    unittest.main()
