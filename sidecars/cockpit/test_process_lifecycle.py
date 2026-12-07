import json
import os
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from process_lifecycle import SidecarLifecycle


class ProcessLifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        kill_patch = patch('process_lifecycle.os.kill')
        self.kill = kill_patch.start()
        self.addCleanup(kill_patch.stop)

    def instance(self, pid, *, parent=50, install='install'):
        with patch('process_lifecycle.os.getpid', return_value=pid):
            return SidecarLifecycle(self.root / install, self.root / 'state', initial_ppid=parent)

    def run_instance(self, pid, **kwargs):
        instance = self.instance(pid, **kwargs)
        instance.__enter__()
        self.addCleanup(self.process_exits, instance)
        return instance

    @staticmethod
    def process_exits(instance):
        # No real processes or signals: model the kernel closing the lease.
        if instance._lease is not None:
            os.close(instance._lease)
            instance._lease = None

    def test_parent_change_requests_shutdown_once(self):
        instance = self.instance(101)
        stop = Mock()
        with patch('process_lifecycle.os.getppid', side_effect=[50, 51]):
            instance.check_parent(stop)
            stop.assert_not_called()
            instance.check_parent(stop)
            instance.check_parent(stop)
        stop.assert_called_once_with()

    def test_initial_parent_one_does_not_enable_monitoring(self):
        instance = self.instance(101, parent=1)
        stop = Mock()
        with patch('process_lifecycle.os.getppid', return_value=50):
            instance.check_parent(stop)
        stop.assert_not_called()

    def test_takeover_waits_for_exit_and_records_successor(self):
        old = self.run_instance(101)

        def terminate(pid, sig):
            self.assertEqual((pid, sig), (101, signal.SIGTERM))
            old.__exit__(None, None, None)
            self.assertEqual(json.loads(old._record.read_text())['pid'], 101)
            self.assertIsNotNone(old._lease)
            self.process_exits(old)

        self.kill.side_effect = terminate
        with self.instance(102) as successor:
            self.assertEqual(json.loads(successor._record.read_text())['pid'], 102)
            self.kill.assert_called_once_with(101, signal.SIGTERM)
        self.assertFalse(old._record.exists())

    def test_takeover_escalates_only_if_old_instance_has_not_exited(self):
        old = self.run_instance(101)

        def signal_old(pid, sig):
            if sig == signal.SIGKILL:
                self.process_exits(old)

        self.kill.side_effect = signal_old
        with (
            patch('process_lifecycle._wait_for_unlock', side_effect=[False, True]),
            self.instance(102),
        ):
            self.assertEqual(self.kill.call_args_list, [call(101, signal.SIGTERM), call(101, signal.SIGKILL)])

    def test_stale_pid_record_does_not_signal_unrelated_process(self):
        old = self.run_instance(101)
        self.process_exits(old)
        self.assertTrue(old._record.exists())
        with self.instance(102) as successor:
            self.kill.assert_not_called()
            self.assertEqual(json.loads(successor._record.read_text())['pid'], 102)

    def test_reload_keeps_pid_lease_and_original_parent(self):
        old = self.run_instance(101)
        with patch.dict(os.environ):
            old.prepare_reload()
            with self.instance(101, parent=1) as reloaded:
                old._lease = None  # exec replaced the old object, not its descriptor.
                self.kill.assert_not_called()
                stop = Mock()
                with patch('process_lifecycle.os.getppid', return_value=1):
                    reloaded.check_parent(stop)
                stop.assert_called_once_with()

    def test_shutdown_does_not_clear_another_pids_record(self):
        with self.instance(101) as old:
            replacement = {'pid': 102, 'install_dir': old.install_dir}
            old._record.write_text(json.dumps(replacement))
        self.assertEqual(json.loads(old._record.read_text()), replacement)

    def test_other_install_directory_does_not_take_over(self):
        with self.instance(101) as first, self.instance(102, install='other') as second:
            self.kill.assert_not_called()
            self.assertEqual(json.loads(first._record.read_text())['pid'], 101)
            self.assertEqual(json.loads(second._record.read_text())['pid'], 102)
