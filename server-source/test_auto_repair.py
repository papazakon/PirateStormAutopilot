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


if __name__ == '__main__':
    unittest.main()
