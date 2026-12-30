import json
import tempfile
import unittest
from pathlib import Path

from server import Relay


class UpstreamBackoffTests(unittest.TestCase):
    def make_relay(self, path):
        return Relay('x' * 64, '127.0.0.1', 722, 843, 18724,
                     '127.0.0.1', 722, '127.0.0.1', path)

    def test_every_early_failure_gets_fixed_30_second_backoff(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            relay = self.make_relay(path)
            relay.record_upstream_failure(1)
            self.assertEqual(relay.upstream_failure_streak, 1)
            self.assertGreater(relay.upstream_backoff_remaining(), 29)
            relay.upstream_block_until = 0
            relay.record_upstream_failure(1)
            self.assertEqual(relay.upstream_failure_streak, 2)
            self.assertGreater(relay.upstream_backoff_remaining(), 29)
            self.assertLessEqual(relay.upstream_backoff_remaining(), 30)

    def test_backoff_survives_service_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            first = self.make_relay(path)
            first.record_upstream_failure(1)
            second = self.make_relay(path)
            self.assertEqual(second.upstream_failure_streak, 1)
            self.assertGreater(second.upstream_backoff_remaining(), 29)

    def test_first_server_data_clears_backoff(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            relay = self.make_relay(path)
            relay.record_upstream_failure(1)
            relay.record_upstream_success()
            self.assertEqual(relay.upstream_failure_streak, 0)
            self.assertEqual(relay.upstream_backoff_remaining(), 0)
            saved = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(
                saved['upstream_backoff']['failure_streak'], 0)


if __name__ == '__main__':
    unittest.main()
