import unittest

from monitor import vector_alert_lines, log_summary, notification_needed


class VectorAlertTest(unittest.TestCase):
    def setUp(self):
        self.container = {'Name': '/supabase-vector',
                          'State': {'Running': True, 'Health': {'Status': 'healthy'}}}
        self.conflict = 'ERROR docker_logs: Error in communication with Docker daemon. status_code: 409'
        self.real = 'ERROR docker_logs: Error in communication with Docker daemon. status_code: 500'

    def test_isolated_conflict(self):
        self.assertEqual(vector_alert_lines(self.container, [self.conflict]), [])

    def test_real_error_still_notifies(self):
        lines = vector_alert_lines(self.container, [self.conflict, self.real])
        summary = log_summary(lines)
        self.assertEqual(summary['count'], 1)
        self.assertTrue(notification_needed({}, {'logs:supabase-vector': summary}))

    def test_repeated_conflicts_retained(self):
        self.assertEqual(len(vector_alert_lines(self.container, [self.conflict] * 2)), 2)

    def test_unhealthy_vector_retains_conflict(self):
        self.container['State']['Health']['Status'] = 'unhealthy'
        self.assertEqual(vector_alert_lines(self.container, [self.conflict]), [self.conflict])

    def test_other_service_retains_conflict(self):
        self.container['Name'] = '/pattern-service'
        self.assertEqual(vector_alert_lines(self.container, [self.conflict]), [self.conflict])
