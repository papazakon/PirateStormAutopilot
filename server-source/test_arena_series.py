import json
import tempfile
import tkinter as tk
import unittest
from pathlib import Path

from arena_planner import ArenaPlanner
from arena_series import ArenaSeries, _migrate, check_arena_profile, new_arena_profile


CAT = {
    ("item", 46): "Щит-качалка",
    ("item", 59): "Орлиная слепота",
    ("item", 82): "Шок-ракета",
    ("item", 119): "Полярный волк",
    ("item", 7): "Ракета-гроза",
    ("order", 1): "Приказ",
}
IMPACT = {("item", 59), ("item", 82), ("item", 119), ("item", 7)}


class SeriesTests(unittest.TestCase):
    def make(self, profile=None, **changes):
        value = new_arena_profile() if profile is None else profile
        value.update(changes)
        self.profile = value
        self.runner = ArenaSeries(value, CAT, IMPACT)
        self.runner.begin(0, 123)
        return self.runner

    def advance(self, now, **changes):
        defaults = dict(effects={}, distance=110, ammo="stone", ready_at=0,
                        personal_ready_at=0, player=True)
        defaults.update(changes)
        return self.runner.advance(now, **defaults)

    def cast(self, now, ident, result="hit", **changes):
        events = self.advance(now, **changes)
        casts = [event for event in events if event["event"] == "cast"]
        self.assertEqual(len(casts), 1, events)
        event = casts[0]
        self.assertEqual(event["action"][1], ident)
        self.assertTrue(self.runner.resolve(now, event["serial"], 123, result))
        return event

    def test_default_profile_is_complete_schema_two(self):
        profile = new_arena_profile()
        self.assertEqual(profile["schema"], 2)
        self.assertEqual(
            [(row["id"], row["delay_ms"], row["guard"], row["radius"], row["opening"])
             for row in profile["steps"]],
            [(46, 0, False, None, "skip"), (59, 801, True, None, "wait"),
             (82, 3000, True, None, "wait"), (119, 3000, True, 110, "wait")])
        self.assertEqual(check_arena_profile(profile, CAT), profile)

    def test_exact_success_timeline_uses_outgoing_send_time(self):
        self.make()
        for now, ident in ((0, 46), (801, 59), (3801, 82), (6801, 119)):
            if now:
                self.assertEqual(self.advance(now - 1), [])
            self.cast(now, ident)
        self.assertIsNone(self.runner.target)

    def test_gateway_write_time_reanchors_step_and_counter(self):
        self.make(counter=True)
        cast, counter = self.advance(0)
        self.assertTrue(self.runner.mark_dispatched(
            cast["serial"], cast["target"], 75))
        self.assertTrue(self.runner.mark_counter_dispatched(
            counter["serial"], counter["target"], 80))
        self.assertEqual((self.runner.sent, self.runner.deadline), (75, 575))
        self.assertEqual(self.runner.shot["at"], 80)
        self.assertEqual(
            self.runner.resolve(100, cast["serial"], cast["target"], "hit"),
            "advanced")
        self.assertEqual(self.runner.deadline, 876)

    def test_refusal_retries_immediately_and_respects_limit(self):
        profile = new_arena_profile()
        profile["step_retries"] = 1
        self.make(profile)
        first = self.advance(0)[0]
        self.assertEqual(self.runner.resolve(20, first["serial"], 123, "refused"), "retry")
        retry = self.advance(20)[0]
        self.assertEqual(retry["attempt"], 2)
        self.assertEqual(self.runner.resolve(30, retry["serial"], 123, "refused"), "skipped")
        self.assertEqual(self.runner.deadline, 30)

    def test_missing_impact_cannot_repeat_an_accepted_rocket(self):
        runner = self.make()
        self.cast(0, 46)
        rocket = self.advance(801)[0]
        runner.resolve(850, rocket["serial"], 123, "active")
        events = self.advance(1301)
        self.assertEqual([e['event'] for e in events], ['timeout', 'skip'])
        self.assertEqual(self.advance(1601), [])
        self.cast(1602, 82)

    def test_personal_cooldown_skips_even_while_stunned_and_guarded(self):
        rocket = dict(new_arena_profile()['steps'][1], delay_ms=0)
        runner = self.make(counter=True, steps=[rocket])
        events = self.advance(0, personal_ready_at=60000, own_effects={7}, effects={1: None})
        self.assertEqual([e['event'] for e in events], ['skip'])
        self.assertEqual(events[0]['reason'], 'personal_cooldown')
        self.assertIsNone(runner.deadline)
        self.assertEqual(self.advance(5000, own_effects={7}), [])
        self.assertEqual([e['event'] for e in self.advance(5001)], ['counter'])

    def test_timeout_does_not_retry_when_inventory_reports_personal_cooldown(self):
        runner = self.make()
        self.advance(0)
        events = self.advance(500, personal_ready_at=60000)
        self.assertEqual(events[-1]['reason'], 'personal_cooldown')
        self.assertEqual(runner.index, 1)
        self.assertEqual(self.advance(500, ready_at=801), [])
        self.cast(801, 59)

    def test_timeout_is_logged_then_retried(self):
        self.make()
        first = self.advance(0)[0]
        self.assertEqual(self.advance(499), [])
        timeout = self.advance(500)
        self.assertEqual(timeout[0]["event"], "timeout")
        self.assertEqual(timeout[0]["serial"], first["serial"])
        retry = self.advance(500)[0]
        self.assertEqual((retry["event"], retry["attempt"]), ("cast", 2))

    def test_miss_advances_at_shared_window_instead_of_long_delay(self):
        self.make()
        self.cast(0, 46)
        missile = self.advance(801)[0]
        self.assertEqual(self.runner.resolve(900, missile["serial"], 123, "miss"), "advanced")
        self.assertEqual(self.runner.deadline, 1602)
        self.assertEqual(self.advance(1601), [])
        self.assertEqual(self.advance(1602)[0]["action"], ("item", 82))

    def test_successful_impact_uses_configured_delay(self):
        self.make()
        self.cast(0, 46)
        missile = self.advance(801)[0]
        self.assertEqual(self.runner.resolve(820, missile["serial"], 123, "active"), "pending")
        self.assertEqual(self.runner.resolve(900, missile["serial"], 123, "hit"), "advanced")
        self.assertEqual(self.runner.deadline, 3801)

    def test_first_step_skip_and_wait_modes(self):
        self.make()
        skipped = self.advance(0, ready_at=500)
        self.assertEqual((skipped[0]["event"], skipped[0]["reason"]),
                         ("skip", "global_cooldown"))
        self.assertEqual(self.runner.current[:2], ("item", 59))
        self.assertEqual(self.advance(499, ready_at=500), [])
        self.assertEqual(self.advance(500, ready_at=500)[0]["action"], ("item", 59))

        profile = new_arena_profile()
        profile["steps"][0]["opening"] = "wait"
        self.make(profile)
        self.assertEqual(self.advance(0, ready_at=500), [])
        self.assertEqual(self.runner.current[:2], ("item", 46))
        self.assertEqual(self.advance(500, ready_at=500)[0]["action"], ("item", 46))

    def test_retry_after_stun_waits_only_for_remaining_shared_window(self):
        self.make(step_retries=1)
        first = self.advance(0)[0]
        self.assertEqual(self.runner.resolve(5, first['serial'], 123, 'refused'), 'retry')
        self.assertEqual(self.advance(5, own_effects={7}, ready_at=801), [])
        self.assertIsNone(self.runner.wake_at)
        self.assertEqual(self.advance(700, ready_at=801), [])
        self.assertEqual(self.runner.wake_at, 801)
        retry = self.advance(801, ready_at=801)[0]
        self.assertEqual((retry['attempt'], retry['action']), (2, first['action']))

    def test_repeated_stun_and_changed_enemy_guard_do_not_accumulate_delays(self):
        profile = new_arena_profile()
        profile['steps'] = [dict(profile['steps'][1], delay_ms=0)]
        self.make(profile)
        for now, own, target in [(0, {7}, {1: None}), (400, {53}, {}),
                                 (500, set(), {6: 2600}), (800, {7}, {1: None}),
                                 (1800, set(), {1: None, 6: None}),
                                 (1900, set(), {6: None})]:
            self.assertEqual(self.advance(now, own_effects=own, effects=target), [])
            self.assertEqual(self.runner.tries, 0)
        self.assertEqual(self.advance(1901, effects={})[0]['at'], 1901)

    def test_target_death_cancels_both_stunned_retries(self):
        self.make(counter=True)
        first, shot = self.advance(0)
        self.runner.resolve_counter(1, shot['serial'], 123, 'refused', defer_retry=True)
        self.runner.resolve(1, first['serial'], 123, 'refused')
        self.assertEqual(self.advance(1, own_effects={53}), [])
        self.assertEqual(self.advance(2, own_effects={53}, available=False), [])
        self.assertIsNone(self.runner.wake_at)
        self.assertEqual(self.advance(3), [])
        self.assertIsNone(self.runner.counter_retry)

    def test_missing_and_personal_cooldown_skip_any_step(self):
        self.make()
        event = self.advance(0, missing=True)[0]
        self.assertEqual(event["reason"], "missing")
        event = self.advance(0, personal_ready_at=60000)[0]
        self.assertEqual(event["reason"], "personal_cooldown")
        self.assertEqual(self.runner.current[:2], ("item", 82))

    def test_guard_waits_for_both_protections_and_release(self):
        profile = new_arena_profile()
        profile["steps"] = profile["steps"][1:2]
        self.make(profile)
        self.assertEqual(self.advance(801, effects={1:1000, 6:1200}), [])
        self.assertTrue(self.runner.waiting)
        self.assertEqual(self.runner.until, 1200)
        self.assertEqual(self.advance(1000, effects={6:1200}), [])
        event = self.advance(1200, effects={})[0]
        self.assertEqual(event["action"], ("item", 59))

    def test_unknown_protection_waits_for_explicit_release(self):
        profile = new_arena_profile()
        profile["steps"] = profile["steps"][1:2]
        self.make(profile)
        self.assertEqual(self.advance(801, effects={1:None}), [])
        self.assertTrue(self.runner.waiting)
        self.assertIsNone(self.runner.wake_at)
        self.assertEqual(self.advance(9000, effects={1:None}), [])
        self.assertEqual(self.advance(9000, effects={})[0]["event"], "cast")

    def test_mine_radius_skips_without_cast(self):
        profile = new_arena_profile()
        profile["steps"] = profile["steps"][3:]
        self.make(profile)
        event = self.advance(3000, distance=110.01)[0]
        self.assertEqual((event["event"], event["reason"]), ("skip", "radius"))
        self.assertIsNone(self.runner.target)

    def test_counter_is_parallel_and_has_independent_retry(self):
        profile = new_arena_profile()
        profile.update(counter=True, step_retries=1)
        self.make(profile)
        cast, shot = self.advance(0)
        self.assertEqual((cast["event"], shot["event"], shot["ammo"]),
                         ("cast", "counter", "stone"))
        retry = self.runner.resolve_counter(10, shot["serial"], 123, "refused")[0]
        self.assertEqual(retry["attempt"], 2)
        self.assertEqual(self.runner.resolve_counter(20, retry["serial"], 123, "refused"), [])

    def test_counter_keeps_target_when_only_step_is_skipped(self):
        profile = new_arena_profile()
        profile.update(counter=True, steps=profile["steps"][:1])
        self.make(profile)
        skipped, shot = self.advance(0, missing=True)
        self.assertEqual(skipped["event"], "skip")
        self.assertEqual((shot["event"], shot["target"]), ("counter", 123))
        self.assertEqual(self.runner.target, 123)
        self.assertEqual(
            self.runner.resolve_counter(20, shot["serial"], 123, "hit"), [])
        self.assertIsNone(self.runner.target)

    def test_reservation_only_covers_last_shared_window(self):
        profile = new_arena_profile()
        profile["reserve"] = True
        self.make(profile)
        self.cast(0, 46)
        self.assertTrue(self.runner.reserved(0))
        self.assertTrue(self.runner.reserved(1))
        self.cast(801, 59)
        self.assertFalse(self.runner.reserved(2999))
        self.assertTrue(self.runner.reserved(3000))

    def test_profile_is_detached_and_validation_rejects_bad_values(self):
        profile = new_arena_profile()
        runner = ArenaSeries(profile, CAT, IMPACT)
        profile["steps"][1]["delay_ms"] = 9999
        self.assertEqual(runner.rows[1][2], 801)
        bad = new_arena_profile()
        bad["gap_ms"] = 800
        with self.assertRaises(ValueError):
            check_arena_profile(bad, CAT)
        bad = new_arena_profile()
        bad["steps"] = []
        with self.assertRaises(ValueError):
            check_arena_profile(bad, CAT)

    def test_legacy_and_accidental_one_row_migration(self):
        old = {
            "first":["item",46], "steps":[["item",59,3000,True,False]],
            "gap_ms":801, "delay_ms":0, "step_retries":2,
            "reserve":True, "counter":False,
        }
        migrated = _migrate(old)
        self.assertEqual(migrated["schema"], 2)
        self.assertEqual([row["id"] for row in migrated["steps"]], [46,59])
        accidental = new_arena_profile()
        accidental.pop("schema")
        accidental["steps"] = accidental["steps"][:1]
        restored = _migrate(accidental)
        self.assertEqual([row["id"] for row in restored["steps"]], [46,59,82,119])


class EditorTests(unittest.TestCase):
    def make_editor(self, root, destination):
        editor = ArenaPlanner(root, CAT, destination)
        root.update_idletasks()
        return editor

    def test_default_profile_preview_and_small_layout(self):
        with tempfile.TemporaryDirectory() as folder:
            root = tk.Tk()
            root.attributes("-alpha", 0)
            try:
                editor = self.make_editor(root, Path(folder) / "arena_series.json")
                self.assertEqual(editor.profile(), new_arena_profile())
                self.assertIn("6801", editor.output.get("1.0", "end"))
                for height in (490, 590, 680):
                    root.geometry(f"{editor.px(790)}x{editor.px(height)}")
                    root.update()
                    self.assertGreater(editor.canvas.winfo_height(), 0)
                editor.distance.set("111")
                editor.preview()
                self.assertIn("Шаг пропущен: radius", editor.output.get("1.0", "end"))
            finally:
                root.destroy()

    def test_edit_save_load_and_schema_roundtrip(self):
        with tempfile.TemporaryDirectory() as folder:
            root = tk.Tk()
            root.withdraw()
            try:
                destination = Path(folder) / "arena_series.json"
                editor = self.make_editor(root, destination)
                editor.rows[0]["opening"].set("Ждать окно")
                editor.rows[1]["delay"].set("1200")
                editor.rows[3]["radius"].set("130")
                editor.move(1, 1)
                editor.save()
                saved = json.loads(destination.read_text(encoding="utf-8"))
                self.assertEqual(saved["schema"], 2)
                self.assertEqual(saved["steps"][0]["opening"], "wait")
                self.assertEqual(saved["steps"][2]["delay_ms"], 1200)
                self.assertEqual(saved["steps"][3]["radius"], 130)
                reopened = self.make_editor(tk.Toplevel(root), destination)
                self.assertEqual(reopened.profile(), saved)
            finally:
                root.destroy()


if __name__ == "__main__":
    unittest.main()
