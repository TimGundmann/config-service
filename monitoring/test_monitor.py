import unittest
from unittest.mock import patch
import json
import sys
import tempfile
import types
from pathlib import Path
import monitor
from monitor import disk_issues, log_summary, notification_needed, new_log_lines


class MonitorTests(unittest.TestCase):
    def test_overlap_is_available_as_context_but_not_counted_as_new_errors(self):
        lines = ['2026-10-24T08:59:59.999999999Z ERROR old\n',
                 '2026-10-24T09:00:00.000000000Z ERROR new\n']
        since = 1792832400
        self.assertEqual(log_summary(new_log_lines(lines, since))['count'], 1)

    def test_disk_threshold_and_inodes(self):
        self.assertEqual(disk_issues('/data', 89.9, 89.9), {})
        self.assertIn('disk:/data', disk_issues('/data', 90, 20))
        self.assertIn('inodes:/data', disk_issues('/data', 20, 90))

    def test_log_detection_does_not_expose_secrets_or_personal_data(self):
        text = 'INFO normal\nERROR user=user@example.com password=secret\nFATAL failure\njava.net.ConnectException: refused\n'
        result = log_summary(text.splitlines())
        self.assertEqual(result['count'], 2)
        self.assertNotIn('secret', str(result))
        self.assertNotIn('example.com', str(result))
        self.assertEqual(log_summary(['INFO healthy'])['count'], 0)

    def test_notify_new_recovered_and_worse_but_not_unchanged(self):
        self.assertFalse(notification_needed({}, {}))
        self.assertTrue(notification_needed({}, {'http': {'count': 1}}))
        self.assertFalse(notification_needed({'http': {'count': 1}}, {'http': {'count': 1}}))
        self.assertTrue(notification_needed({'http': {'count': 1}}, {}))
        self.assertTrue(notification_needed({'logs:a': {'count': 2}}, {'logs:a': {'count': 4}}))
        self.assertTrue(notification_needed({'disk:/': {'count': 1, 'percent': 90}},
                                            {'disk:/': {'count': 1, 'percent': 95}}))

    def test_failed_mail_does_not_advance_log_cursor_or_clear_incident(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            base = Path(folder)
            (base / 'config.json').write_text('{}')
            original = {'cursors': {'container': 123}, 'notified': {}}
            (base / 'state.json').write_text(json.dumps(original))
            fake_lock = types.SimpleNamespace(LOCK_EX=1, LOCK_NB=2, flock=lambda *a: None)
            with patch.object(monitor, 'BASE', base), patch.object(sys, 'argv', ['monitor']), \
                    patch.dict(sys.modules, {'fcntl': fake_lock}), \
                    patch.object(monitor, 'collect', return_value=({'http': {'count': 1, 'message': 'offline'}}, {'container': 456}, {})), \
                    patch.object(monitor, 'send_mail', side_effect=RuntimeError('SMTP unavailable')):
                with self.assertRaises(RuntimeError):
                    monitor.main()
            self.assertEqual(json.loads((base / 'state.json').read_text()), original)
            self.assertFalse(json.loads((base / 'status.json').read_text())['mail_ok'])


if __name__ == '__main__':
    unittest.main()

class LogNotificationTests(unittest.TestCase):
    def test_log_only_subject_does_not_claim_service_outage(self):
        self.assertEqual(monitor.alarm_subject({'logs:supabase-pooler': {}}),
                         '[Knittynetwork] Logadvarsel')
        self.assertEqual(monitor.alarm_subject({'service:supabase-pooler': {}, 'logs:x': {}}),
                         '[Knittynetwork] Alarm: problemer fundet')
        self.assertEqual(monitor.alarm_subject({}), '[Knittynetwork] Kontrol uden fejl')

    def test_recovery_describes_log_window(self):
        result = monitor.report({}, {'logs:supabase-pooler': {}})
        self.assertIn('Ingen nye fejlmarkeringer i logs: supabase-pooler', result)
        self.assertNotIn('Løst siden sidste kontrol: logs:', result)

    def test_rejected_connections_and_real_database_errors_remain_visible(self):
        lines = ['2026-11-01T09:33:07Z [error] ClientHandler: (ENOIDENTIFIER) no tenant identifier provided',
                 '2026-11-01T09:34:00Z FATAL database unavailable']
        self.assertEqual(monitor.log_summary(lines)['count'], 2)


class MailNoiseTests(unittest.TestCase):
    def test_quiet_window_does_not_recover_or_realert_same_family(self):
        error = {'logs:pattern-service': {'count': 1, 'families': ['a']}}
        self.assertTrue(notification_needed({}, error))
        state = monitor.notification_state({}, error)
        self.assertFalse(notification_needed(state, {}))
        self.assertFalse(notification_needed(state, error))
        self.assertTrue(notification_needed(state, {'logs:pattern-service': {'count': 1, 'families': ['b']}}))

    def test_mixed_alert_retains_log_history_and_service_recovery(self):
        previous = {'logs:pattern-service': {'count': 1, 'families': ['a']}, 'http': {'count': 1}}
        self.assertTrue(notification_needed(previous, {}))
        state = monitor.notification_state(previous, {})
        self.assertNotIn('http', state)
        self.assertFalse(notification_needed(state, {'logs:pattern-service': {'count': 1, 'families': ['a']}}))
        self.assertTrue(notification_needed(state, {'http': {'count': 1}}))

    def test_count_is_events_and_family_excludes_timestamp_and_private_values(self):
        def trace(stamp, text):
            return [stamp + ' ERROR java.lang.IllegalStateException: ' + text,
                    stamp + '\tat com.knittynetwork.Test.run(Test.java:1)',
                    stamp + ' Caused by: java.net.SocketTimeoutException: timeout',
                    stamp + '\tat java.net.Socket.connect(Socket.java:1)']
        first = monitor.log_summary(trace('2026-12-14T01:00:00Z', 'private-one'))
        second = monitor.log_summary(trace('2026-12-14T02:00:00Z', 'private-two'))
        self.assertEqual(first['count'], 1)
        self.assertEqual(first['families'], second['families'])
        self.assertNotIn('private', str(first))
        different = monitor.log_summary(['2026-12-14T02:00:00Z ERROR java.lang.NullPointerException: other'])
        self.assertNotEqual(first['families'], different['families'])

    def test_more_severe_occurrence_of_same_exception_is_new(self):
        warn = monitor.log_summary(['2026-12-14T01:00:00Z WARN java.lang.IllegalStateException: failure'])
        error = monitor.log_summary(['2026-12-14T02:00:00Z ERROR java.lang.IllegalStateException: failure'])
        self.assertNotEqual(warn['families'], error['families'])

    def test_main_persists_log_history_without_sending_quiet_window_mail(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            (base / 'config.json').write_text('{}')
            issue = {'logs:pattern-service': {'count': 1, 'families': ['a'], 'message': 'sanitized'}}
            fake_lock = types.SimpleNamespace(LOCK_EX=1, LOCK_NB=2, flock=lambda *a: None)
            with patch.object(monitor, 'BASE', base), patch.object(sys, 'argv', ['monitor']), \
                    patch.dict(sys.modules, {'fcntl': fake_lock}), \
                    patch.object(monitor, 'collect', side_effect=[(issue, {}, {}), ({}, {}, {}), (issue, {}, {})]), \
                    patch.object(monitor, 'send_mail') as sender:
                for _ in range(3):
                    monitor.main()
                self.assertEqual(sender.call_count, 1)
            self.assertIn('logs:pattern-service', json.loads((base / 'state.json').read_text())['notified'])

    def test_unknown_errors_remain_distinct_and_secrets_are_hashed(self):
        first = monitor.log_summary(['2026-12-14T01:00:00Z ERROR first password=secret'])
        second = monitor.log_summary(['2026-12-14T02:00:00Z ERROR second'])
        self.assertNotEqual(first['families'], second['families'])
        self.assertNotIn('secret', str(first))

    def test_worsening_counts_still_alert_and_new_families_accumulate(self):
        old = {'logs:a': {'count': 2, 'families': ['a']}}
        new = {'logs:a': {'count': 4, 'families': ['b']}}
        self.assertTrue(notification_needed(old, new))
        state = monitor.notification_state(old, new)
        self.assertEqual(state['logs:a']['families'], ['a', 'b'])
        self.assertFalse(notification_needed(state, {'logs:a': {'count': 1, 'families': ['a']}}))


class StartupHealthTests(unittest.TestCase):
    def container(self):
        return {'Name': '/pattern-service-blue-aaaaaaaaaaaa', 'Config': {'Image': 'pattern:' + 'a' * 40},
                'State': {'Running': True, 'OOMKilled': False}, 'RestartCount': 0}

    def test_namespace_health_allows_bootstrap_filter_without_docker_healthcheck(self):
        container = self.container()
        with patch.object(monitor, 'run', return_value='{"status":"UP"}') as probe:
            result = monitor.startup_filter_container(container, True)
        self.assertEqual(result['State']['Health']['Status'], 'healthy')
        self.assertIn('pattern-service-blue-aaaaaaaaaaaa', probe.call_args.args[0])
        self.assertIn('127.0.0.1:8889/patterns/actuator/health', probe.call_args.args[0][-1])
        self.assertNotIn('Health', container['State'])

    def test_unknown_failed_unhealthy_or_standby_health_preserves_events(self):
        container = self.container()
        with patch.object(monitor, 'run', return_value='{"status":"DOWN"}'):
            self.assertEqual(monitor.startup_filter_container(container, True), container)
        with patch.object(monitor, 'run', side_effect=RuntimeError()):
            self.assertEqual(monitor.startup_filter_container(container, True), container)
        container['State']['Health'] = {'Status': 'unhealthy'}
        with patch.object(monitor, 'run') as probe:
            self.assertEqual(monitor.startup_filter_container(container, True), container)
            self.assertEqual(monitor.startup_filter_container(container, False), container)
            probe.assert_not_called()
