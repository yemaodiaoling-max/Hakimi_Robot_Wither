"""High-band affinity curve: harder at high scores, but never a hard wall."""
import sqlite3
import statistics
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from hakimi.curation import impression_events
from hakimi.memory.relationship_policy import normalize_event, score_change
from hakimi.social.affinity_curve import (
    DAILY_CAP_START, HIGH_BAND_FLOOR, adjust_affinity, high_band_factor,
)

_MAJOR_REASON = "Verified substantive evidence across repeated observations."
SEEDS = [f"relationship-event:{i}" for i in range(1, 801)]


def mean_gain(previous, step=1, impact="ordinary"):
    return statistics.mean(
        adjust_affinity(previous, min(100, previous + step), impact, seed=seed)["delta"]
        for seed in SEEDS
    )


class HighBandFactorTests(unittest.TestCase):
    def test_factor_halves_every_ten_points_above_sixty_five_with_a_floor(self):
        self.assertEqual(high_band_factor(50), 1.0)
        self.assertEqual(high_band_factor(64), 1.0)
        self.assertEqual(high_band_factor(65), 1.0)
        self.assertAlmostEqual(high_band_factor(75), 0.5)
        self.assertAlmostEqual(high_band_factor(85), 0.25)
        self.assertEqual(high_band_factor(95), HIGH_BAND_FLOOR)
        self.assertEqual(high_band_factor(100), HIGH_BAND_FLOOR)
        values = [high_band_factor(p) for p in range(0, 101)]
        self.assertTrue(all(a >= b for a, b in zip(values, values[1:])))


class SeededIncreaseTests(unittest.TestCase):
    def test_below_the_high_band_full_steps_apply(self):
        for seed in SEEDS[:50]:
            self.assertEqual(adjust_affinity(60, 61, seed=seed)["delta"], 1)
            self.assertEqual(adjust_affinity(50, 100, seed=seed)["delta"], 3)
            self.assertEqual(adjust_affinity(64, 100, "minor", seed=seed)["delta"], 1)

    def test_same_seed_is_deterministic(self):
        for previous in (66, 75, 88, 97):
            first = adjust_affinity(previous, previous + 1, seed="relationship-event:42")
            again = adjust_affinity(previous, previous + 1, seed="relationship-event:42")
            self.assertEqual(first, again)

    def test_former_walls_now_move_with_the_expected_mean(self):
        # Legacy (unseeded) +1 events stop at 65, +2 at 71, +3 at 73, all at 80.
        for previous in (65, 70, 73, 75, 80, 85, 90, 99):
            expected = high_band_factor(previous)
            gain = mean_gain(previous)
            self.assertGreater(gain, 0, previous)
            self.assertAlmostEqual(gain, expected, delta=0.07, msg=previous)
        self.assertAlmostEqual(mean_gain(75, step=3), 1.5, delta=0.12)
        self.assertAlmostEqual(mean_gain(85, step=2), 0.5, delta=0.08)

    def test_higher_scores_are_still_harder(self):
        gains = [mean_gain(p) for p in (60, 70, 80, 90)]
        self.assertTrue(all(a > b for a, b in zip(gains, gains[1:])), gains)

    def test_single_event_never_exceeds_its_step_or_overshoots(self):
        for seed in SEEDS[:200]:
            three = adjust_affinity(75, 100, seed=seed)["delta"]
            self.assertIn(three, (1, 2))
            top = adjust_affinity(99, 100, seed=seed)
            self.assertLessEqual(top["applied"], 100)
            self.assertEqual(adjust_affinity(100, 100, seed=seed)["delta"], 0)

    def test_steady_positive_contact_climbs_past_the_old_ceiling(self):
        score = 65
        for seed in SEEDS[:100]:
            score = adjust_affinity(score, min(100, score + 1), seed=seed)["applied"]
        self.assertGreaterEqual(score, 80)
        self.assertLess(score, 100)

    def test_decreases_major_and_unseeded_calls_keep_the_legacy_curve(self):
        for previous in (30, 60, 80):
            self.assertEqual(adjust_affinity(previous, 0, seed="x"), adjust_affinity(previous, 0))
        major = dict(impact="major", confidence=100, reason=_MAJOR_REASON, evidence_count=1)
        self.assertEqual(adjust_affinity(80, 100, seed="x", **major), adjust_affinity(80, 100, **major))
        self.assertEqual(adjust_affinity(80, 100)["delta"], 0)
        self.assertEqual(adjust_affinity(65, 66)["delta"], 0)
        self.assertEqual(adjust_affinity(None, 90, seed="x")["applied"], 65)

    def test_invalid_seed_is_rejected(self):
        for seed in ("", 5, b"x"):
            with self.assertRaises(ValueError):
                adjust_affinity(70, 71, seed=seed)


class ScoreChangeSeedTests(unittest.TestCase):
    def event(self, event_id, kind="praise"):
        return normalize_event(
            dict(event_type=kind, evidence="actual source", event_id=event_id,
                 reaction_type="positive", reaction_source="reply",
                 reaction_evidence="I welcome this"),
            "actual source", reply_texts=("I welcome this",),
        )

    def test_affinity_uses_the_event_seed_and_closeness_keeps_its_ceiling(self):
        gains = [score_change("affinity", 80, self.event(i)) for i in range(1, 801)]
        self.assertAlmostEqual(statistics.mean(gains), high_band_factor(80), delta=0.07)
        self.assertEqual(score_change("affinity", 80, self.event(7)),
                         score_change("affinity", 80, self.event(7)))
        for i in range(1, 50):
            self.assertEqual(score_change("closeness", 80, self.event(i, "banter")), 0)
        self.assertEqual(score_change("affinity", 50, self.event(3, "practical_help")), 2)


class DailyCapTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(impression_events.SCHEMA)
        zone = ZoneInfo("America/New_York")
        self.now = datetime(2026, 12, 5, 15, 0, tzinfo=zone).timestamp()
        self.yesterday = (datetime(2026, 12, 5, 15, 0, tzinfo=zone) - timedelta(days=1)).timestamp()

    def effect(self, event_id, delta, at, target="42", scope="groups"):
        self.db.execute("INSERT INTO impression_effects VALUES (?,?,?,?,?,?,?,?,?)",
                        (scope, target, event_id, delta, 0, None, "positive", "", at))

    def cap(self, start, change=1, impact="ordinary", event_id=99):
        return impression_events._daily_capped_affinity(
            self.db, "groups", "42", event_id, self.now, start, change, impact)

    def test_first_high_band_gain_of_the_day_is_allowed(self):
        self.effect(1, 1, self.yesterday)
        self.assertEqual(self.cap(DAILY_CAP_START), (1, False))

    def test_second_high_band_gain_on_the_same_day_is_capped(self):
        self.effect(1, 1, self.now - 3600)
        self.assertEqual(self.cap(75), (0, True))
        self.assertEqual(self.cap(75, change=2), (0, True))

    def test_cap_ignores_low_scores_major_events_losses_and_the_event_itself(self):
        self.effect(1, 1, self.now - 3600)
        self.assertEqual(self.cap(DAILY_CAP_START - 1), (1, False))
        self.assertEqual(self.cap(80, change=3, impact="major"), (3, False))
        self.assertEqual(self.cap(80, change=-1), (-1, False))
        self.assertEqual(self.cap(80, event_id=1), (1, False))
        self.effect(2, -2, self.now - 60)
        self.effect(3, 1, self.now - 60, target="77")
        self.assertEqual(impression_events._affinity_gained_today(
            self.db, "groups", "42", 99, self.now), 1)

    def test_multi_point_gain_is_trimmed_to_the_remaining_allowance(self):
        self.assertEqual(self.cap(72, change=2), (1, True))


if __name__ == "__main__":
    unittest.main()
