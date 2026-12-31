import tempfile
import unittest
from pathlib import Path

from auto_repair import AutoRepair


class AutoRepairTests(unittest.TestCase):
    def test_old_failure_floor_does_not_override_manual_delay(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'repair.json'
            path.write_text(
                '{"version":1,"quiet_delay_s":6.092,'
                '"manual_quiet_delay_s":1.0,"failure_floor_s":6.092}',
                encoding='utf-8')
            repair = AutoRepair(path)
            self.assertEqual(repair.manual_quiet_delay, 1.0)
            self.assertEqual(repair.quiet_delay, 1.0)
            self.assertEqual(repair.failure_floor, 0.0)

    def test_outgoing_attack_uses_exact_configured_delay(self):
        repair = AutoRepair()
        repair.set_manual_quiet_delay(1.0)
        repair.observe({'dir': 'out', 'id': 1023}, now=10.0)
        snapshot = {'player': {'hp': 900, 'max_hp': 1000}}
        self.assertIsNone(repair.next_message(
            snapshot, True, True, True, now=10.999))
        self.assertEqual(repair.next_message(
            snapshot, True, True, True, now=11.001), 1070)

    def test_incoming_damage_advances_deadline_by_full_rtt(self):
        repair = AutoRepair()
        repair.set_manual_quiet_delay(1.0)
        repair.set_network_rtt(0.05)
        full = {'player': {'hp': 1000, 'max_hp': 1000}}
        damaged = {'player': {'hp': 900, 'max_hp': 1000}}
        repair.next_message(full, True, True, True, now=20.0)
        self.assertIsNone(repair.next_message(
            damaged, True, True, True, now=20.05))
        self.assertIsNone(repair.next_message(
            damaged, True, True, True, now=20.999))
        self.assertEqual(repair.next_message(
            damaged, True, True, True, now=21.001), 1070)

    def test_known_hp_without_maximum_can_start_repair(self):
        repair = AutoRepair()
        snapshot = {'player': {'hp': 34453, 'max_hp': None}}
        self.assertEqual(repair.next_message(
            snapshot, True, True, True, now=10.0), 1070)
        self.assertAlmostEqual(repair.next_deadline(34453, None),
                               repair.last_sent + repair.response_timeout)

    def test_damage_interrupts_active_fixed_interval_repair_and_rearms(self):
        repair = AutoRepair()
        repair.set_manual_quiet_delay(1.0)
        repair.retry_interval_ms = 253
        snapshot = {'player': {'hp': 900, 'max_hp': 1000}}
        self.assertEqual(repair.next_message(
            snapshot, True, True, True, now=10.0), 1070)
        repair.observe({'dir': 'in', 'id': 1072}, now=10.01)
        self.assertTrue(repair.active)
        repair.record_health(800, 10.20)
        self.assertFalse(repair.active)
        self.assertIsNone(repair.next_message(
            {'player': {'hp': 800, 'max_hp': 1000}},
            True, True, True, now=11.199))
        self.assertEqual(repair.next_message(
            {'player': {'hp': 800, 'max_hp': 1000}},
            True, True, True, now=11.201), 1070)

    def test_damage_cancels_unanswered_request_and_rearms(self):
        repair = AutoRepair()
        repair.set_manual_quiet_delay(1.0)
        repair.retry_interval_ms = 253
        self.assertEqual(repair.next_message(
            {'player': {'hp': 900, 'max_hp': 1000}},
            True, True, True, now=10.0), 1070)
        repair.record_health(800, 10.2)
        self.assertFalse(repair.pending)
        self.assertIsNone(repair.next_message(
            {'player': {'hp': 800, 'max_hp': 1000}},
            True, True, True, now=11.199))
        self.assertEqual(repair.next_message(
            {'player': {'hp': 800, 'max_hp': 1000}},
            True, True, True, now=11.201), 1070)

    def test_unanswered_fixed_interval_request_times_out_and_retries(self):
        repair = AutoRepair()
        repair.retry_interval_ms = 253
        snapshot = {'player': {'hp': 900, 'max_hp': 1000}}
        self.assertEqual(repair.next_message(
            snapshot, True, True, True, now=10.0), 1070)
        self.assertIsNone(repair.next_message(
            snapshot, True, True, True,
            now=10.0 + repair.response_timeout + .001))
        self.assertFalse(repair.pending)
        self.assertEqual(repair.last_decision, 'response_timeout')
        self.assertEqual(repair.next_message(
            snapshot, True, True, True,
            now=10.0 + repair.response_timeout + .102), 1070)

    def test_accepted_fixed_interval_repair_without_hp_growth_restarts(self):
        repair = AutoRepair()
        repair.retry_interval_ms = 253
        snapshot = {'player': {'hp': 900, 'max_hp': 1000}}
        self.assertEqual(repair.next_message(
            snapshot, True, True, True, now=10.0), 1070)
        repair.observe({'dir': 'in', 'id': 1072}, now=10.01)
        self.assertIsNone(repair.next_message(
            snapshot, True, True, True, now=12.509))
        self.assertEqual(repair.next_message(
            snapshot, True, True, True, now=12.511), 1071)
        self.assertEqual(repair.last_decision, 'active_without_hp_progress')
        self.assertEqual(repair.next_message(
            snapshot, True, True, True, now=12.612), 1070)

    def test_own_attack_clears_stale_active_and_uses_shot_delay(self):
        repair = AutoRepair()
        repair.retry_interval_ms = 253
        repair.shot_delay = 0.0
        snapshot = {'player': {'hp': 900, 'max_hp': 1000}}
        self.assertEqual(repair.next_message(
            snapshot, True, True, True, now=10.0), 1070)
        repair.observe({'dir': 'in', 'id': 1072}, now=10.01)
        repair.observe({'dir': 'out', 'id': 1023}, now=10.2)
        self.assertFalse(repair.active)
        self.assertEqual(repair.next_message(
            snapshot, True, True, True, now=10.201), 1070)

    def test_full_hp_clears_active_even_without_stop_packet(self):
        repair = AutoRepair()
        repair.retry_interval_ms = 253
        snapshot = {'player': {'hp': 900, 'max_hp': 1000}}
        self.assertEqual(repair.next_message(
            snapshot, True, True, True, now=10.0), 1070)
        repair.observe({'dir': 'in', 'id': 1072}, now=10.01)
        self.assertEqual(repair.next_message(
            {'player': {'hp': 1000, 'max_hp': 1000}},
            True, True, True, now=10.2), 1071)
        self.assertFalse(repair.active)
        self.assertEqual(repair.last_decision, 'full_hp_stop')


if __name__ == '__main__':
    unittest.main()
