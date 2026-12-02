import tempfile
import unittest
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from services import db
from views.insights import _calorie_chart, _weight_chart


class InsightsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db_path = patch.object(db, "DB_PATH", Path(directory.name) / "insights.db")
        db_path.start()
        self.addCleanup(db_path.stop)
        db.init_db()
        db.create_user("insights-test", "password")
        self.user = db.check_login("insights-test", "password")
        self.user_id = self.user["id"]

    def test_daily_totals_match_diary_for_edits_and_exclude_other_accounts(self):
        day = "2026-11-18"
        db.add_food_entry(self.user_id, day, "Lunch", "Edited portion", 101, 9, 15, 2, quantity=100)
        db.add_food_entry(self.user_id, day, "Dinner", "Full portion", 400, 30, 45, 10)
        entry = db.get_food_entries(self.user_id, day)[0]
        db.update_food_quantity(self.user_id, day, entry["id"], 150)
        db.add_food_entry(self.user_id, "2026-11-21", "Lunch", "Outside range", 900, 0, 0, 0)
        db.create_user("other-account", "password")
        other_id = db.check_login("other-account", "password")["id"]
        db.add_food_entry(other_id, day, "Lunch", "Other account", 500, 35, 40, 15)

        diary = db.get_food_entries(self.user_id, day)
        totals = db.get_daily_food_totals(self.user_id, day, "2026-11-20")
        self.assertEqual(totals, [{
            "log_date": day,
            **{key: sum(entry[key] for entry in diary) for key in db.FOOD_NUTRIENTS},
        }])

    def test_calorie_chart_uses_logged_heights_and_keeps_unlogged_day_empty(self):
        days = [
            {"log_date": "2026-11-18", "calories": 1800, "protein_g": 100, "carbs_g": 175, "fat_g": 60},
            {"log_date": "2026-11-20", "calories": 2200, "protein_g": 0, "carbs_g": 0, "fat_g": 0},
        ]
        start, end = date(2026, 11, 18), date(2026, 11, 20)
        bars, rule = _calorie_chart(days, start, end, 2000).to_dict()["layer"]
        heights = defaultdict(float)
        for segment in bars["data"]["values"]:
            heights[segment["log_date"]] += segment["kcal"]
        self.assertAlmostEqual(heights["2026-11-18"], 1800)
        self.assertEqual(heights["2026-11-20"], 2200)
        self.assertNotIn("2026-11-19", heights)
        self.assertIn(
            {"year": 2026, "month": 11, "date": 19, "utc": True},
            bars["encoding"]["x"]["axis"]["values"],
        )
        self.assertEqual(rule["data"]["values"], [{"average": 2000}])
        self.assertEqual(rule["mark"]["strokeDash"], [1, 4])
        self.assertEqual(bars["mark"]["cornerRadiusTopLeft"], bars["mark"]["cornerRadiusTopRight"])
        self.assertEqual(
            {segment["log_date"]: segment["top"] for segment in bars["data"]["values"] if segment["top_segment"]},
            dict(heights),
        )
        self.assertEqual(bars["encoding"]["y"]["scale"]["domain"], [0, 2376])
        smaller = _calorie_chart(days[:1], start, start, 1800).to_dict()["layer"][0]
        self.assertAlmostEqual(smaller["encoding"]["y"]["scale"]["domain"][1], 1944)

    def test_slider_updates_metrics_and_all_includes_earlier_weigh_ins(self):
        today = date.today()
        earlier = today - timedelta(days=10)
        first_weight = today - timedelta(days=40)
        for logged_date, kcal, kg in ((earlier, 1600, 72.0), (today, 2200, 71.0)):
            db.add_food_entry(self.user_id, logged_date.isoformat(), "Lunch", "Food", kcal, 90, 150, 43)
            db.save_weight_entry(self.user_id, logged_date.isoformat(), kg)
        db.save_weight_entry(self.user_id, first_weight.isoformat(), 73.0)

        app = AppTest.from_string(
            "from views.insights import render_insights_page\nrender_insights_page()",
            default_timeout=30,
        )
        app.session_state.user = self.user
        app.run()
        self.assertFalse(app.exception)
        self.assertEqual(app.metric[0].value, "1,900 kcal")
        self.assertEqual(app.metric[1].value, "2 / 14")
        self.assertEqual(app.metric[2].value, "-1.0 kg")

        presets = app.segmented_control(key="insights_date_range")
        self.assertEqual(presets.options, ["14D", "1M", "3M", "1Y", "All"])
        self.assertEqual(presets.value, "14D")
        slider_key = f"insights_window_{self.user_id}"
        app.slider(key=slider_key).set_value((earlier, earlier)).run()
        self.assertFalse(app.exception)
        self.assertEqual(app.metric[0].value, "1,600 kcal")
        self.assertEqual(app.metric[1].value, "1 / 1")
        self.assertEqual(app.metric[2].value, "—")

        app.segmented_control(key="insights_date_range").set_value("All").run()
        self.assertFalse(app.exception)
        self.assertEqual(app.slider(key=slider_key).value, (first_weight, today))
        self.assertEqual(app.metric[1].value, "2 / 41")
        self.assertEqual(app.metric[2].value, "-2.0 kg")

    def test_chart_groups_wider_ranges_and_averages_only_logged_days(self):
        days = [
            {"log_date": day, "calories": kcal, "protein_g": 100, "carbs_g": 175, "fat_g": 60}
            for day, kcal in [("2026-01-03", 1600), ("2026-01-05", 2400), ("2026-03-16", 1800)]
        ]
        start = date(2026, 1, 3)
        bars, rule = _calorie_chart(days, start, date(2026, 12, 31), 5800 / 3).to_dict()["layer"]
        self.assertEqual(bars["encoding"]["x"]["title"], "Month")
        self.assertIn(
            {"year": 2026, "month": 2, "date": 1, "utc": True},
            bars["encoding"]["x"]["axis"]["values"],
        )
        segments = bars["data"]["values"]
        self.assertEqual({segment["log_date"] for segment in segments}, {"2026-01-01", "2026-03-01"})
        january = [segment for segment in segments if segment["log_date"] == "2026-01-01"]
        self.assertAlmostEqual(sum(segment["kcal"] for segment in january), 2000)
        self.assertEqual((january[0]["logged_days"], january[0]["period_days"]), (2, 29))
        left, right = bars["encoding"]["x"]["scale"]["domain"]
        self.assertLessEqual(left, january[0]["bar_start"])
        self.assertLess(january[0]["bar_end"], right)
        self.assertEqual(bars["encoding"]["y"]["scale"]["domain"], [0, 2160])
        self.assertAlmostEqual(rule["data"]["values"][0]["average"], 5800 / 3)

        weekly = _calorie_chart(days, start, date(2026, 3, 31), 5800 / 3).to_dict()["layer"][0]
        self.assertEqual(weekly["encoding"]["x"]["title"], "Week")
        self.assertEqual(
            {segment["log_date"] for segment in weekly["data"]["values"]},
            {"2025-12-29", "2026-01-05", "2026-03-16"},
        )

    def test_bars_have_equal_widths_including_partial_periods(self):
        for start, end, grain in (
            (date(2026, 11, 20), date(2026, 12, 2), "Day"),
            (date(2026, 10, 25), date(2026, 11, 30), "Week"),
            (date(2026, 7, 31), date(2026, 12, 2), "Month"),
        ):
            with self.subTest(grain=grain):
                logs = [
                    {
                        "log_date": (start + timedelta(days=offset)).isoformat(),
                        "calories": 1800, "protein_g": 100, "carbs_g": 175, "fat_g": 60,
                    }
                    for offset in range((end - start).days + 1)
                ]
                bars = _calorie_chart(logs, start, end, 1800).to_dict()["layer"][0]
                intervals = [
                    (datetime.fromisoformat(segment["bar_start"]), datetime.fromisoformat(segment["bar_end"]))
                    for segment in bars["data"]["values"] if segment["top_segment"]
                ]
                domain_start, domain_end = map(datetime.fromisoformat, bars["encoding"]["x"]["scale"]["domain"])
                self.assertEqual(len({right - left for left, right in intervals}), 1)
                self.assertLessEqual(domain_start, intervals[0][0])
                self.assertLessEqual(intervals[-1][1], domain_end)
                for (_, right), (next_left, _) in zip(intervals, intervals[1:]):
                    self.assertLess(right, next_left)

    def test_charts_use_the_same_date_axis_at_every_grain(self):
        start = date(2026, 1, 1)
        logs = [
            {"log_date": start.isoformat(), "calories": 1800, "protein_g": 100, "carbs_g": 175, "fat_g": 60}
        ]
        weights = [{"log_date": start.isoformat(), "weight_kg": 72}]
        for duration, grain, format_code, tick_count in (
            (14, "Day", "%d %b", 14),
            (30, "Day", "%d %b", 30),
            (90, "Week", "%d %b", 14),
            (365, "Month", "%b %y", 12),
        ):
            with self.subTest(duration=duration):
                end = start + timedelta(days=duration - 1)
                calorie_spec = _calorie_chart(logs, start, end, 1800).to_dict()
                weight_spec = _weight_chart(weights, start, end, "kg", 1).to_dict()
                calorie_axis = calorie_spec["layer"][0]["encoding"]["x"]
                weight_axis = weight_spec["layer"][0]["encoding"]["x"]
                self.assertEqual(calorie_axis["title"], grain)
                self.assertEqual(calorie_axis["scale"], weight_axis["scale"])
                self.assertEqual(calorie_axis["axis"], weight_axis["axis"])
                self.assertEqual(len(calorie_axis["axis"]["values"]), tick_count)
                self.assertEqual(calorie_axis["axis"]["format"], format_code)
                self.assertEqual(calorie_spec["config"]["axisY"], weight_spec["config"]["axisY"])
