# Unit tests for the weight progress check: trend rate vs expected rate, and the advice it gives.
import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from services import db, weight_progress as wp
from services.preference_parser import AIServiceError

START = date(2026, 1, 1)


def weigh_ins(kgs, every=7):
    # one weigh-in every `every` days from START
    return [{"log_date": (START + timedelta(days=every * i)).isoformat(), "weight_kg": kg} for i, kg in enumerate(kgs)]


def expected(start_kg, kg_per_week, days=60):
    # an expected curve that changes at a steady rate
    return {(START + timedelta(days=d)).isoformat(): start_kg + kg_per_week * d / 7 for d in range(days)}


def check(kgs, kg_per_week):
    entries = weigh_ins(kgs)
    return wp.check_progress(entries, [e["weight_kg"] for e in entries], expected(kgs[0], kg_per_week))


def food(day, slot, name, kcal):
    return {"log_date": day, "meal_slot": slot, "food_name": name, "calories": kcal}


FOODS = [
    food("2026-02-01", "Dinner", "Pizza", 900), food("2026-02-01", "Snack", "Cookies", 400),
    food("2026-02-02", "Dinner", "Pizza", 900), food("2026-02-02", "Snack", "Cookies", 400),
    food("2026-02-02", "Lunch", "Salad", 300),
]


class RateTests(unittest.TestCase):
    def test_weekly_rate_is_the_slope_in_kg_per_week(self):
        points = [(START + timedelta(days=d), 80 - d / 7) for d in (0, 7, 14)]
        self.assertAlmostEqual(wp.weekly_rate(points), -1.0)
        self.assertEqual(wp.weekly_rate([(START, 80), (START, 79)]), 0.0)

    def test_on_track(self):
        progress = check([80, 79.5, 79.0, 78.5], -0.5)
        self.assertEqual(progress["status"], "on_track")
        self.assertAlmostEqual(progress["actual_kg_per_week"], -0.5)

    def test_losing_too_slowly_is_behind(self):
        self.assertEqual(check([80, 79.9, 79.8, 79.7], -0.5)["status"], "behind")

    def test_not_losing_at_all_is_behind_even_when_the_plan_is_slow(self):
        # the gap is inside the minimum tolerance, but the plan expects a loss and the trend is flat
        self.assertEqual(check([80, 80, 80, 80.05], -0.08)["status"], "behind")

    def test_losing_too_fast_suggests_eating_more(self):
        progress = check([80, 79, 78, 77], -0.5)
        self.assertEqual(progress["status"], "ahead")
        self.assertEqual(progress["extra_kcal"], 300)  # 0.5 kg a week is 550 kcal a day, capped at 300

    def test_losing_over_1_percent_a_week_is_too_fast_even_on_plan(self):
        # 0.85 kg a week matches the plan, but is just over 1% of 77.45 kg
        progress = check([80, 79.15, 78.3, 77.45], -0.85)
        self.assertEqual(progress["status"], "ahead")
        self.assertEqual(progress["extra_kcal"], 100)

    def test_needs_enough_weigh_ins_over_enough_days(self):
        self.assertEqual(wp.check_progress([], [], {})["status"], "not_enough_data")
        entries = weigh_ins([80, 79.8], every=7)
        self.assertEqual(wp.check_progress(entries, [80, 79.8], expected(80, -0.5))["status"], "not_enough_data")
        entries = weigh_ins([80, 79.9, 79.8], every=3)  # only 6 days apart
        self.assertEqual(wp.check_progress(entries, [80, 79.9, 79.8], expected(80, -0.5))["status"], "not_enough_data")

    def test_only_the_last_4_weeks_count(self):
        # a big early drop, then losing on plan for the last 4 weeks
        progress = check([90, 82, 80, 79.5, 79, 78.5, 78], -0.5)
        self.assertEqual(progress["weigh_ins"], 5)
        self.assertEqual(progress["status"], "on_track")

    def test_extra_calories_are_rounded_and_kept_small(self):
        self.assertEqual(wp.extra_calories(0.05), 100)
        self.assertEqual(wp.extra_calories(0.15), 150)
        self.assertEqual(wp.extra_calories(2), 300)


class MessageTests(unittest.TestCase):
    def test_describe_rate(self):
        self.assertEqual(wp.describe_rate(-0.5), "losing 0.5 kg a week")
        self.assertEqual(wp.describe_rate(0.3, "lb", 2.2), "gaining 0.7 lb a week")
        self.assertEqual(wp.describe_rate(0.01), "holding steady")

    def test_headline_for_each_result(self):
        self.assertIn("doing good", wp.headline(check([80, 79.5, 79.0, 78.5], -0.5)))
        self.assertIn("your plan expects losing 0.5 kg a week", wp.headline(check([80, 79.9, 79.8, 79.7], -0.5)))
        self.assertIn("300 kcal more a day", wp.headline(check([80, 79, 78, 77], -0.5)))
        self.assertIn("not following your diet", wp.headline(check([80, 79, 78, 77], -0.5)))
        self.assertIn("at least 3 times", wp.headline({"status": "not_enough_data"}))


class FoodTests(unittest.TestCase):
    def test_summary_of_the_food_log(self):
        summary = wp.summarize_food(FOODS, 1400)
        self.assertEqual(summary["logged_days"], 2)
        self.assertEqual(summary["average_kcal"], 1450)
        self.assertEqual(summary["days_over_target"], 1)
        self.assertEqual(summary["snack_kcal_per_day"], 400)
        self.assertEqual(summary["snack_share"], 0.28)
        self.assertEqual(summary["top_snacks"], ["cookies"])
        self.assertEqual(summary["top_foods"][0], {"food": "pizza", "calories": 1800, "times": 2, "meals": ["Dinner"]})

    def test_rule_tips_name_the_foods(self):
        tips = wp.rule_tips(wp.summarize_food(FOODS, 1400))
        self.assertIn("50 over your 1,400 kcal target", tips[0])
        self.assertIn("mostly cookies", tips[1])
        self.assertIn("Pizza is your biggest source", tips[2])

    def test_eating_well_under_target_means_not_following_the_diet(self):
        note = wp.under_eating_note(wp.summarize_food(FOODS, 2000))
        self.assertIn("1,450 kcal a day, 550 under your 2,000 kcal target", note)
        self.assertIsNone(wp.under_eating_note(wp.summarize_food(FOODS, 1500)))  # only 50 under
        self.assertIsNone(wp.under_eating_note(wp.summarize_food([], 2000)))

    def test_rule_tips_when_the_log_is_under_target_or_empty(self):
        tips = wp.rule_tips(wp.summarize_food(FOODS, 3000))
        self.assertIn("check that everything is logged", tips[-1])
        self.assertIn("Log what you eat", wp.rule_tips(wp.summarize_food([], 2000))[0])


@patch.dict(os.environ, {"GROQ_API_KEY": "test-key"})
@patch("services.weight_progress.preference_parser.ask_model")
class AITipsTests(unittest.TestCase):
    def setUp(self):
        wp._ai_tips.cache_clear()
        self.summary = wp.summarize_food(FOODS, 1400)

    def test_ai_writes_the_tips_from_the_summary(self, ask):
        ask.return_value = {"tips": [" Skip the evening cookies. ", "", "Have half the pizza."]}
        tips, by_ai = wp.food_tips(self.summary)
        self.assertEqual(tips, ["Skip the evening cookies.", "Have half the pizza."])
        self.assertTrue(by_ai)
        self.assertEqual(json.loads(ask.call_args.args[1])["top_snacks"], ["cookies"])
        # the same summary is only sent once
        wp.food_tips(self.summary)
        ask.assert_called_once()

    def test_rule_tips_when_the_ai_fails_or_says_nothing(self, ask):
        for answer in (AIServiceError("down"), {"tips": []}):
            wp._ai_tips.cache_clear()
            ask.side_effect = answer if isinstance(answer, Exception) else None
            ask.return_value = answer
            with self.assertLogs("services.weight_progress", "WARNING"):
                tips, by_ai = wp.food_tips(self.summary)
            self.assertFalse(by_ai)
            self.assertEqual(tips, wp.rule_tips(self.summary))

    def test_no_ai_without_a_key_or_food_logs(self, ask):
        with patch.dict(os.environ, {"GROQ_API_KEY": ""}):
            self.assertFalse(wp.food_tips(self.summary)[1])
        self.assertFalse(wp.food_tips(wp.summarize_food([], 2000))[1])
        ask.assert_not_called()


class FoodLogQueryTests(unittest.TestCase):
    def test_food_between_two_dates(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        with patch.object(db, "DB_PATH", Path(folder.name) / "app.db"):
            db.init_db()
            db.create_user("joe", "secret1")
            uid = db.check_login("joe", "secret1")["id"]
            for day in ("2026-02-01", "2026-02-05", "2026-02-09"):
                db.add_food_entry(uid, day, "Snack", "Cookies", 200, 2, 30, 8)
            found = db.get_food_entries_between(uid, "2026-02-01", "2026-02-05")
        self.assertEqual([e["log_date"] for e in found], ["2026-02-01", "2026-02-05"])
        self.assertEqual(found[0]["meal_slot"], "Snack")
        self.assertEqual(found[0]["calories"], 200)


if __name__ == "__main__":
    unittest.main()
