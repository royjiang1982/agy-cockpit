"""Regression tests for the cost worker and the live conversation index."""
import calendar
import contextlib
import json
import os
import socket
import sqlite3
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

import analyzer
import cockpit_io
import proto_wire
import cost_runtime
import server
from _cost_test_fixture import patch_cost_state
from agy_cost_events import AgyCostDedup
from annotation_index import AnnotationIndex
from cost_compaction import restore_entry
from cost_schema import valid_event_time
from cost_windows import WindowCosts


NOW = 1_800_000_000.0
BID = '3p-5h'
QUOTA = {BID: {'reset_ts': NOW + 3600, 'observed_at': NOW - 60, 'rem_frac': 0.4}}
REFRESHED_QUOTA = {BID: dict(QUOTA[BID], observed_at=NOW - 10, rem_frac=0.3)}


def legacy_aggregate(files, quota, now):
    daily = {}
    windows = WindowCosts(quota, now)
    dedup = AgyCostDedup(files, now)
    for key, events in files:
        for item in events:
            ts, cost, fam, uid, inp, cache, out, turns, cw, _ = server._normalize_cost_event(item)
            if not valid_event_time(ts, now) or dedup.skip(key, uid, ts):
                continue
            day = datetime.fromtimestamp(ts).date()
            row = daily.setdefault(day, {'turns': 0, 'in': 0, 'cache_write': 0, 'cache': 0, 'out': 0, 'cost': Decimal(0)})
            for field, value in (('turns', turns), ('in', inp - cw), ('cache_write', cw),
                                 ('cache', cache), ('out', out), ('cost', Decimal(str(cost)))):
                row[field] += value
            windows.add(key.partition(':')[0], fam, ts, cost, uid)
    for row in daily.values():
        row["_cost_ticks"] = int(row.pop("cost") * 100_000_000)
    return daily, windows.totals, windows.eligible_estimates()


def without_models(daily):
    return {day: {k: v for k, v in row.items() if k != "model_usage"} for day, row in daily.items()}


class CostRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tick = 100.0
        self.runtime = cost_runtime.CostRuntime()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        tmp = Path(self.stack.enter_context(TemporaryDirectory()))
        self.path = tmp / 'cost_events_cache.json'
        self.events = {
            'agy_tr:main': (NOW, [(NOW - 600, 0.83, 'claude', '1:25:4:2:1799999400')]),
            'grok:thread': (NOW, [(NOW - 0.0006, 0.123456789, 'other', '', 30, 4, 3, 2, 10)]),
            'codex:rollout': (NOW, [(NOW - 86400, 1.23, 'other', '', 0, 4, 0, 0)]),
        }
        patch_cost_state(self.stack, path=self.path, runtime=self.runtime, events=self.events,
                         STATE_FILE=tmp / "view_state.json", _LAST_QUOTA_FETCH_TS=NOW - 60,
                         _QUOTA_CACHE=QUOTA, _LAST_COST_SCAN_TS=NOW)
        self.stack.enter_context(patch.object(cost_runtime.time, 'time', return_value=NOW))
        self.stack.enter_context(patch.object(cost_runtime.time, 'monotonic', side_effect=lambda: self.tick))

    def update(self, name, cost=0.25):
        server._update_conv_cost_events(name, NOW, [(NOW - 600, cost, 'claude', '1:25:4:2:1799999400', 25, 4, 2, 1)])

    def assert_aggregate_matches_legacy(self, quota=QUOTA):
        rows = [(key, events) for key, (_, events) in self.events.items()]
        daily, totals, estimates = legacy_aggregate(rows, quota, NOW)
        self.assertEqual(without_models(server._CALENDAR_DAYS), daily)
        self.assertEqual(server._WINDOW_COSTS, totals)
        self.assertEqual(server._WINDOW_ESTIMATES, estimates)
        for period, expected in server._build_calendar(daily, NOW).items():
            actual = server._CALENDAR_CACHE[period]
            self.assertEqual(actual["summary"], expected["summary"])
            self.assertEqual([{**item, "models": []} for item in actual["items"]], expected["items"])

    def test_callback_marks_dirty_and_worker_coalesces_and_refreshes_periodically(self):
        with patch.object(self.runtime._rows, 'aggregate', wraps=self.runtime._rows.aggregate) as aggregate:
            server._recompute_window_costs_from_memory()
            with patch.object(server, '_recompute_window_costs_from_memory') as recompute:
                self.update('main')
                self.update('child')
                self.update('child')  # Identical analysis must not dirty another generation.
                recompute.assert_not_called()
            self.assertEqual(server._COST_GENERATION, 2)
            self.assertEqual(aggregate.call_count, 1)
            self.tick += 0.3
            server._refresh_window_costs()
            self.assertEqual(aggregate.call_count, 1)
            self.tick += 0.6
            server._refresh_window_costs()
            self.assertEqual(aggregate.call_count, 2)
            self.assert_aggregate_matches_legacy()
            self.tick += 14.9
            server._refresh_window_costs()
            self.assertEqual(aggregate.call_count, 2)
            self.tick += 0.2
            server._refresh_window_costs()
            self.assertEqual(aggregate.call_count, 3)

    def test_status_calendar_reuses_worker_snapshot_until_local_midnight(self):
        server._recompute_window_costs_from_memory()
        previous = server._CALENDAR_CACHE
        tomorrow = datetime.fromtimestamp(NOW) + timedelta(days=1)
        with patch.object(server, '_build_calendar', wraps=server._build_calendar) as build:
            self.assertIs(server._get_live_calendar(), previous)
            build.assert_not_called()
            updated = server._get_live_calendar(tomorrow.timestamp())
            self.assertIsNot(updated, previous)
            self.assertEqual(updated['day']['items'][0]['key'], tomorrow.date().isoformat())
            self.assertIs(server._get_live_calendar(tomorrow.timestamp()), updated)
            build.assert_called_once()

    def test_older_unchanged_transcript_is_repriced_when_parent_scan_finds_enum(self):
        root = self.path.parent
        parent_db = root / 'conversations' / 'parent.db'
        transcript = root / 'brain' / 'child' / '.system_generated' / 'logs' / 'transcript.jsonl'
        old_stamp = NOW - 380 * 86400
        for path, stamp in ((parent_db, NOW), (transcript, old_stamp)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
            os.utime(path, (stamp, stamp))
        key = 'agy_tr:child'
        self.events[key] = (old_stamp, [(old_stamp, 0.3, 'other')])
        self.events['agy_tr:expired'] = (NOW - 401 * 86400, [])
        builtin_models = {}
        replacement = (old_stamp, 0.8, 'claude', '', 100, 0, 10, 1)

        def extract(path, stamp):
            self.assertEqual(path, parent_db)
            builtin_models['child'] = 1400
            return []

        with (
            patch.object(server, 'SUBAGENT_APP_DIRS', [('App', root)]),
            patch.object(server, '_BUILTIN_SUBAGENT_MODEL_ENUM', builtin_models),
            patch.object(server, 'snapshot_builtin_model_enum', side_effect=lambda: dict(builtin_models)),
            patch.object(server, 'get_cached_analysis_events', return_value=None),
            patch.object(server, 'extract_db_cost_events', side_effect=extract),
            patch.object(server, 'scan_cli_session_costs'),
            patch.object(server, 'analyze_agy_transcript_fallback',
                         return_value={'cost_events': [replacement]}) as scan,
        ):
            server._refresh_window_costs(force=True)
            server._refresh_window_costs(force=True)
        scan.assert_called_once_with(transcript)
        self.assertEqual(restore_entry(self.events[key]), (old_stamp, [server._normalize_cost_event(replacement)]))
        self.assertNotIn('agy_tr:expired', self.events)

    def prepare_quota_refresh(self):
        # Already in the cost snapshot but newer than the old quota observation.
        server._update_conv_cost_events('between', NOW, [(NOW - 30, 0.5, 'claude')])
        server._recompute_window_costs_from_memory()
        self.stack.enter_context(patch.object(server, 'fetch_quota_buckets_with_meta',
                                              return_value=(REFRESHED_QUOTA, {'ok': True})))
        self.stack.enter_context(patch.object(server, '_find_cli_bin', return_value=None))

    def test_generation_changed_during_quota_recompute_keeps_estimate_and_stays_dirty(self):
        self.prepare_quota_refresh()
        generation = server._COST_GENERATION
        original = self.runtime._rows.aggregate

        def update_after_snapshot(*args):
            self.assertFalse(server._COST_LOCK.locked())
            self.update('child')
            return original(*args)

        with patch.object(self.runtime._rows, 'aggregate', side_effect=update_after_snapshot):
            server._refresh_quota()
        self.assertEqual(server._COST_GENERATION, generation + 1)
        self.assertEqual(self.runtime._display_generation, generation)
        current = server._get_live_quota_snapshot()[0][BID]
        self.assertEqual(current['observed_at'], REFRESHED_QUOTA[BID]['observed_at'])
        self.assertIs(current['estimate_ok'], True)
        self.assertAlmostEqual(current['estimate_usd'], 1.33)

        self.tick += 1.0
        server._refresh_window_costs()
        self.assertEqual(self.runtime._display_generation, server._COST_GENERATION)
        self.assert_aggregate_matches_legacy(REFRESHED_QUOTA)
        current = server._get_live_quota_snapshot()[0][BID]
        self.assertIs(current['estimate_ok'], True)
        self.assertAlmostEqual(current['estimate_usd'], 1.58)

    def test_quota_read_during_refresh_keeps_previous_cost_snapshot(self):
        self.prepare_quota_refresh()
        before, old_fetched_at = server._get_live_quota_snapshot()
        self.assertIs(before[BID]['estimate_ok'], True)
        self.assertAlmostEqual(before[BID]['estimate_usd'], 0.83)
        self.assertEqual(old_fetched_at, NOW - 60)
        entered, may_continue = threading.Event(), threading.Event()
        original = self.runtime._rows.aggregate
        reader, state_lock = threading.current_thread(), server._STATE_LOCK

        def pause_after_snapshot(*args):
            entered.set()
            if not may_continue.wait(4):
                raise TimeoutError('test quota refresh stalled')
            return original(*args)

        def publish_on_reader_unlock(*_):
            state_lock.release()
            if threading.current_thread() is reader:
                may_continue.set()
                refresh.result(timeout=4)

        with patch.object(self.runtime._rows, 'aggregate', side_effect=pause_after_snapshot), \
                ThreadPoolExecutor(max_workers=1) as worker:
            refresh = worker.submit(server._refresh_quota)
            try:
                self.assertTrue(entered.wait(4))
                self.assertEqual(server._get_live_quota_snapshot(), (before, old_fetched_at))
                # Publish between the reader's first unlock and any later cache read.
                with patch.object(server, '_STATE_LOCK') as reader_lock:
                    reader_lock.__enter__.side_effect = state_lock.acquire
                    reader_lock.__exit__.side_effect = publish_on_reader_unlock
                    self.assertEqual(server._get_live_quota_snapshot(), (before, old_fetched_at))
            finally:
                may_continue.set()
            self.assertTrue(refresh.result(timeout=4)['refreshed'])

        after, fetched_at = server._get_live_quota_snapshot()
        self.assertEqual(after[BID]['observed_at'], REFRESHED_QUOTA[BID]['observed_at'])
        self.assertIs(after[BID]['estimate_ok'], True)
        self.assertAlmostEqual(after[BID]['estimate_usd'], 1.33)
        self.assertEqual(fetched_at, NOW)

    def test_failed_quota_aggregation_does_not_publish_or_save(self):
        self.prepare_quota_refresh()
        before = server._get_live_quota_snapshot()
        quota, estimates = server._QUOTA_CACHE, server._WINDOW_ESTIMATES
        with patch.object(self.runtime._rows, 'aggregate', side_effect=RuntimeError('aggregation failed')), \
                patch.object(server, '_save_persisted_state') as save:
            with self.assertRaisesRegex(RuntimeError, 'aggregation failed'):
                server._refresh_quota()
        self.assertIs(server._QUOTA_CACHE, quota)
        self.assertIs(server._WINDOW_ESTIMATES, estimates)
        self.assertEqual(server._get_live_quota_snapshot(), before)
        save.assert_not_called()

    def test_failed_cost_snapshot_replace_preserves_prior_file_without_temporary_file(self):
        self.update("main")
        server._save_cost_events_cache()
        baseline = self.path.read_bytes()
        self.update("child")
        with (patch.object(cockpit_io.os, "replace", side_effect=OSError("replace failed")),
              self.assertLogs(server._LOG, level="ERROR")):
            server._save_cost_events_cache()
        self.assertEqual(self.path.read_bytes(), baseline)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_serialization_and_replace_release_reader_lock_and_keep_newer_generation_dirty(self):
        self.events['pi:long'] = (NOW, [(NOW - i, 0.0123456789, 'other') for i in range(257)])
        self.update('main')
        entered, may_continue = threading.Event(), threading.Event()
        dumps, replace = json.dumps, os.replace
        unlocked = []

        def note_lock():
            acquired = server._COST_LOCK.acquire(blocking=False)
            unlocked.append(acquired)
            if acquired:
                server._COST_LOCK.release()

        def encode(*args, **kwargs):
            note_lock()
            entered.set()
            if not may_continue.wait(4):
                raise TimeoutError('test writer stalled')
            return dumps(*args, **kwargs)

        def rename(*args):
            note_lock()
            return replace(*args)

        with patch.object(cost_runtime.json, 'dumps', side_effect=encode), patch.object(cockpit_io.os, 'replace', side_effect=rename):
            worker = threading.Thread(target=server._save_cost_events_cache, daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(4))
                self.assertTrue(server._COST_LOCK.acquire(blocking=False))
                server._COST_LOCK.release()
                self.update('child')
            finally:
                may_continue.set()
                worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertTrue(len(unlocked) > 1 and all(unlocked))
        first = json.loads(self.path.read_text())
        self.assertEqual(set(first['files']), set(self.events) - {'db:child'})
        self.tick += 16
        server._refresh_window_costs()
        second = json.loads(self.path.read_text())
        self.assertEqual(second['files'], {
            key: [mtime, [list(server._normalize_cost_event(item)) for item in rows]]
            for key, (mtime, rows) in self.events.items()
        })

    @unittest.skipUnless(hasattr(time, 'tzset'), 'platform has no tzset')
    def test_cached_dates_match_legacy_across_midnight_and_zone_changes(self):
        files = [('db:boundary', [])]
        for day in (datetime(1987, 10, 25), datetime(2025, 3, 9), datetime(2025, 4, 6), datetime(2025, 11, 2)):
            start = calendar.timegm(day.timetuple())
            for offset in range(-86400, 86400, 15 * 60):
                ts = start + offset - 0.0006
                files[0][1].append((ts, 0.123456789, 'claude', '', 20, 2, 1, 1, 4))
        for zone in ('UTC0', 'Asia/Kathmandu', 'America/St_Johns', 'Australia/Lord_Howe'):
            with self.subTest(zone=zone):
                with patch.dict(os.environ, {'TZ': zone}):
                    time.tzset()
                    expected = legacy_aggregate(files, QUOTA, NOW)
                    with patch.object(cost_runtime, 'datetime', wraps=datetime) as clock:
                        daily, *windows = self.runtime._rows.aggregate(files, QUOTA, NOW, server._normalize_cost_event)
                        self.assertEqual((without_models(daily), *windows), expected)
                        self.assertGreater(clock.fromtimestamp.call_count, 0)
                        clock.fromtimestamp.reset_mock()
                        daily, *windows = self.runtime._rows.aggregate(files, QUOTA, NOW, server._normalize_cost_event)
                        self.assertEqual((without_models(daily), *windows), expected)
                        clock.fromtimestamp.assert_not_called()
                time.tzset()


class ServerHotPathTests(unittest.TestCase):
    def test_hot_reload_stats_at_most_once_per_interval(self):
        with (
            patch.object(server, '_LAST_PY_MTIME_CHECK', 0.0),
            patch.object(server.time, 'monotonic', side_effect=[1.5, 1.65, 2.9, 3.0]),
            patch.object(server, '_snapshot_py_mtimes', return_value=server.START_PY_MTIMES) as snapshot,
        ):
            for expected_scans in (1, 1, 1, 2):
                self.assertFalse(server._hot_reload_if_changed())
                self.assertEqual(snapshot.call_count, expected_scans)

    def test_worker_backs_off_until_ui_is_active(self):
        stop = Mock()
        stop.is_set.return_value = False
        clock = iter((NOW, NOW + 2, NOW + 4, NOW + 5, NOW + 14))
        preheated = []

        def wait(delay):
            now = next(clock, None)
            if now is None:
                return True
            wall_time.return_value = now
            if now == NOW + 4:
                server._LAST_UI_ACTIVITY_TS = now
            return False

        stop.wait.side_effect = wait
        with (
            patch.object(server, '_STOP_EVENT', stop),
            patch.object(server, '_LAST_UI_ACTIVITY_TS', NOW - 61),
            patch.object(server.time, 'time', return_value=NOW) as wall_time,
            patch.object(server.time, 'monotonic', side_effect=lambda: wall_time.return_value - NOW),
            patch.object(server, '_refresh_window_costs') as refresh,
            patch.object(server, '_preheat_recent_app_conversations') as preheat,
        ):
            preheat.side_effect = lambda: preheated.append(wall_time.return_value)
            server._quota_and_cost_worker()
        self.assertEqual(stop.wait.call_args_list, [call(2.0)] * 3 + [call(1.0)] * 3)
        self.assertEqual(refresh.call_args_list, [call(scan_interval=120.0)] * 2 + [call(scan_interval=15.0)] * 3)
        self.assertEqual(preheated, [NOW + 4, NOW + 14])

    def test_corrupt_view_state_is_preserved_and_recreated_if_removed(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'view_state.json'
            original = b'{"vtimes":'
            path.write_bytes(original)
            with patch.object(server, 'STATE_FILE', path), patch.object(server, '_STATE_FILE_DAMAGED', False):
                with self.assertLogs(server._LOG, level='WARNING'):
                    server._load_persisted_state()
                self.assertFalse(server._save_persisted_state())
                self.assertEqual(path.read_bytes(), original)
                path.unlink()

                def write_state(path, payload, *, fsync):
                    self.assertTrue(fsync)
                    self.assertFalse(server._STATE_LOCK.locked())
                    cockpit_io.atomic_write_text(path, payload, fsync=fsync)

                with patch.object(server, 'atomic_write_text', side_effect=write_state) as write:
                    self.assertTrue(server._save_persisted_state())
                    write.assert_called_once()
                self.assertIn('vtimes', json.loads(path.read_bytes()))
                self.assertTrue(server._save_persisted_state())

    def test_status_etag_and_empty_not_modified_response(self):
        def request(etag=None):
            headers = f'If-None-Match: {etag}\r\n' if etag else ''
            client, handler_socket = socket.socketpair()
            with client, handler_socket:
                client.settimeout(5)
                client.sendall(f'GET /api/status HTTP/1.1\r\nHost: localhost\r\n{headers}\r\n'.encode())
                server.StatuslineHandler(handler_socket, ('127.0.0.1', 0), None)
                handler_socket.close()
                with client.makefile('rb') as response:
                    status = int(response.readline().split()[1])
                    headers = {}
                    while (line := response.readline()) not in (b'\r\n', b''):
                        key, value = line.decode().split(':', 1)
                        headers[key] = value.strip()
                    return status, headers, response.read()

        with (
            patch.object(server, '_touch_ui_activity'),
            patch.object(server, 'resolve_active_and_list', return_value=('', [])),
            patch.object(server, '_get_live_quota_snapshot', return_value=({}, 0.0)),
            patch.object(server, '_get_live_calendar', return_value={}),
            patch.object(server, '_current_ui_version', return_value=30),
            patch.object(server, 'get_live_theme', return_value='dark') as theme,
        ):
            status, headers, body = request()
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['theme'], 'dark')
            etag = headers['ETag']
            self.assertRegex(etag, r'^"[0-9a-f]{16}"$')
            status, headers, body = request(etag)
            self.assertEqual((status, headers['ETag'], body), (304, etag, b''))
            theme.return_value = 'light'
            status, headers, body = request(etag)
            self.assertEqual(status, 200)
            self.assertNotEqual(headers['ETag'], etag)
            self.assertEqual(json.loads(body)['theme'], 'light')


class AnnotationIndexTests(unittest.TestCase):
    def setUp(self):
        self.tick = 100.0
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(self.stack.enter_context(TemporaryDirectory()))
        self.annotations = self.base / 'annotations'
        self.annotations.mkdir()
        self.stack.enter_context(patch.object(analyzer, 'APP_DIRS', [('App', self.base)]))
        self.stack.enter_context(patch.object(analyzer, '_ANNOTATIONS_INDEX', AnnotationIndex()))
        self.stack.enter_context(patch.object(analyzer.time, 'monotonic', side_effect=lambda: self.tick))

    def rewrite(self, cid, text, ns):
        path = self.annotations / f'{cid}.pbtxt'
        path.write_text(text, encoding='utf-8')
        os.utime(path, ns=(ns, ns))
        return path.stat().st_mtime_ns

    def test_only_changed_file_is_reparsed_and_bad_rewrite_keeps_archived_flag(self):
        reference = 1_750_000_000_000_000_000
        self.rewrite('a', 'title: "Old" last_user_view_time: { seconds: 40 nanos: 125000000 }', reference)
        self.rewrite('b', 'last_user_view_time: { seconds: 10 }', reference)
        with contextlib.closing(sqlite3.connect(self.base / 'conversation_summaries.db')) as con, con:
            con.execute('CREATE TABLE conversation_summaries (conversation_id, title)')
            con.executemany('INSERT INTO conversation_summaries VALUES (?, ?)', [('a', 'Fallback A'), ('b', 'Fallback B')])
        with patch.object(analyzer, 'parse_annotation_text', wraps=proto_wire.parse_annotation_text) as parse:
            titles, views, _ = analyzer.read_annotations()
            self.assertEqual(dict(titles), {'a': 'Old', 'b': 'Fallback B'})
            self.assertEqual(views['a'], 40.125)
            self.assertEqual(parse.call_count, 2)
            mtime = self.rewrite('a', 'title: "New" archived: true last_user_view_time: { seconds: 41 }', reference + 1000)
            self.tick += 0.1
            self.assertEqual(analyzer.read_annotations()[0]['a'], 'Old')
            self.tick += AnnotationIndex.TTL + 0.01 - 0.1
            titles, views, mtimes = analyzer.read_annotations()
            self.assertEqual((titles['a'], titles['b'], views['a'], mtimes['a']), ('New', 'Fallback B', 41, mtime))
            self.assertTrue(titles.by_source[str(self.base), 'a']['archived'])
            self.assertEqual(parse.call_count, 3)
            self.rewrite('a', 'title: "unterminated', reference + 2000)
            self.tick += AnnotationIndex.TTL + 0.01
            titles, views, _ = analyzer.read_annotations()
            self.assertEqual(titles['a'], 'Fallback A')
            self.assertNotIn('a', views)
            stale = titles.by_source[str(self.base), 'a']
            self.assertTrue(stale['archived'] and stale['annotation_error'])
            self.assertEqual(stale['title'], 'New')
            self.assertEqual(parse.call_count, 4)

    def test_same_view_timestamp_switches_by_annotation_mtime(self):
        reference = 1_750_000_000_000_000_000
        conversations = self.base / 'conversations'
        conversations.mkdir()
        for cid in 'ab':
            (conversations / f'{cid}.db').touch()
        text = 'last_user_view_time: { seconds: 40 }'
        self.rewrite('a', text, reference)
        self.rewrite('b', 'last_user_view_time: { seconds: 39 }', reference)
        for name, value in {
            'APP_DIRS': analyzer.APP_DIRS, '_CONVERSATION_INDEX_CACHE': None,
            '_CURRENT_ACTIVE_ID': '', '_PREV_VTIMES': {}, '_PREV_PBTXT_MTIMES_NS': {},
            '_PREV_MAX_VTIME': 0.0,
        }.items():
            self.stack.enter_context(patch.object(server, name, value))
        self.stack.enter_context(patch.object(server, '_save_persisted_state'))
        self.assertEqual(server.resolve_active_and_list()[0], 'a')
        self.rewrite('b', text, reference + 1000)
        self.tick += AnnotationIndex.TTL + 0.01
        self.assertEqual(server.resolve_active_and_list()[0], 'b')
        self.rewrite('a', text, reference + 2000)
        self.tick += AnnotationIndex.TTL + 0.01
        self.assertEqual(server.resolve_active_and_list()[0], 'a')


if __name__ == '__main__':
    unittest.main()
