"""Offline regressions for quota probe responses and executable lookup."""
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import agy_quota
import cockpit_io
import rpc_quota


class QuotaProbeTests(unittest.TestCase):
    def test_cli_lookup_caches_hit_and_miss_until_ttl_or_path_change(self):
        with (TemporaryDirectory() as tmp,
              patch.object(cockpit_io, "_CLI_BIN_CACHE", cockpit_io.BoundedCache()),
              patch.object(cockpit_io.time, "monotonic", return_value=1) as clock,
              patch.object(cockpit_io.shutil, "which", return_value=None) as search,
              patch.dict(os.environ, {"PATH": tmp})):
            name = "test-cli"
            self.assertIsNone(cockpit_io.find_cli_bin(name, extra_dirs=()))
            self.assertIsNone(cockpit_io.find_cli_bin(name, extra_dirs=()))
            search.assert_called_once_with(name)

            cli = Path(tmp) / name
            cli.touch()
            cli.chmod(0o700)
            self.assertEqual(cockpit_io.find_cli_bin(name, extra_dirs=(cli.parent,)), str(cli))
            cli.unlink()
            self.assertEqual(cockpit_io.find_cli_bin(name, extra_dirs=(cli.parent,)), str(cli))
            clock.return_value = 31
            self.assertIsNone(cockpit_io.find_cli_bin(name, extra_dirs=(cli.parent,)))

            with patch.dict(os.environ, {"PATH": str(cli)}):
                search.return_value = str(cli)
                self.assertEqual(cockpit_io.find_cli_bin(name, extra_dirs=(cli.parent,)), str(cli))

    def test_agy_probes_only_on_request_without_walking_databases(self):
        payload = {"command": {"data": {"groups": [{"buckets": [
            {"id": "gemini-5h", "remaining_fraction": .8},
        ]}]}}}
        run = Mock(return_value=json.dumps(payload))
        with (patch.multiple(agy_quota, _AGY_QUOTA_CACHE={}, _LAST_AGY_FETCH_TS=0,
                             _LAST_AGY_FETCH_OK=True, _LAST_AGY_SUCCESS_MTIME=0, _LAST_AGY_META={}),
              patch.object(agy_quota, "max_agy_db_mtime") as scan):
            self.assertFalse(agy_quota.fetch_agy_quota(cli_bin="agy", run_cmd=run)[1]["probed"])
            run.assert_not_called()
            rows, meta = agy_quota.fetch_agy_quota(cli_bin="agy", run_cmd=run, force_refresh=True)
            self.assertTrue(meta["ok"])
            self.assertEqual(rows["gemini-5h"]["rem_frac"], .8)
        scan.assert_not_called()
        run.assert_called_once()

    def test_partial_droid_probe_keeps_only_newly_parsed_windows(self):
        with (TemporaryDirectory() as tmp,
              patch.multiple(rpc_quota, _DROID_QUOTA_CACHE={}, FACTORY_SESSIONS_DIR=Path(tmp)),
              patch.object(rpc_quota, "Path", return_value=Path(tmp)),
              patch.object(rpc_quota, "_find_cli_bin", return_value="droid"),
              patch.object(rpc_quota.pty, "openpty", return_value=(1, 2)),
              patch.object(rpc_quota.os, "set_inheritable"),
              patch.object(rpc_quota.os, "close"),
              patch.object(rpc_quota.fcntl, "ioctl"),
              patch.object(rpc_quota, "_start_probe"),
              patch.object(rpc_quota, "_finish_probe"),
              patch.object(rpc_quota.time, "monotonic", return_value=0),
              patch.object(rpc_quota.select, "select", return_value=([1], [], [])),
              patch.object(rpc_quota.os, "read", side_effect=[b"Weekly 25% (2 days)", b"", b""])):
            seed = {"droid-5h": {"rem_frac": .25}, "droid-monthly": {"rem_frac": .50}}
            rows = rpc_quota.fetch_droid_quota(seed, force_refresh=True)
            self.assertEqual(set(rows), {"droid-installed", "droid-weekly"})
            self.assertEqual(rows["droid-weekly"]["rem_frac"], .75)
            with self.assertLogs(rpc_quota.__name__, level="WARNING") as logs:
                self.assertEqual(rpc_quota.fetch_droid_quota(force_refresh=True), rows)
            self.assertIn("no usage windows found", logs.output[0])

    def test_source_failures_preserve_healthy_results_and_agy_status(self):
        base_meta = {"reason": "manual", "probed": True, "ok": True, "error": ""}
        with (patch.object(rpc_quota, "_find_cli_bin", return_value="agy"),
              patch.object(rpc_quota, "fetch_agy_quota", return_value=({}, base_meta)),
              patch.object(rpc_quota, "fetch_codex_quota", side_effect=OSError("broken rollout")),
              patch.object(rpc_quota, "fetch_droid_quota", return_value={"droid-installed": {"installed": True}}),
              patch.object(rpc_quota, "fetch_grok_quota", side_effect=RuntimeError())):
            rows, meta = rpc_quota.fetch_quota_buckets_with_meta(force_refresh=True)
        self.assertEqual(rows, {"droid-installed": {"installed": True}})
        self.assertEqual(meta, {**base_meta, "source_errors": {
            "codex": "broken rollout", "grok": "RuntimeError",
        }})
