# Unit tests (black-box) for the Weight page: the summary cards and history, logging
# a weight, editing and deleting a weigh-in and the range buttons. Also the chart
# helpers' edge cases, which the page only reaches with unusual data.
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from time import time
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

from services import db, targets
from views.weight import _line_window, _preset_window, clamp_window
from integration_services import PROFILE

TODAY = date.today()


class WeightPageTests(unittest.TestCase):
    """A user with ten weigh-ins, one every three days up to yesterday."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db_path = patch.object(db, "DB_PATH", Path(folder.name) / "weight.db")
        db_path.start()
        self.addCleanup(db_path.stop)
        db.init_db()
        db.create_user("joe", "secret1")
        self.user = db.check_login("joe", "secret1")
        db.save_profile(self.user["id"], PROFILE)
        for number, days_ago in enumerate(range(28, 0, -3)):
            day = (TODAY - timedelta(days=days_ago)).isoformat()
            db.save_weight_entry(self.user["id"], day, round(76.0 - 0.2 * number, 1),
                                 "Felt bloated" if days_ago == 1 else "")
        self.entries = db.get_weight_entries(self.user["id"])
        self.latest = self.entries[-1]  # yesterday, 74.2 kg

    def open_page(self):
        app = AppTest.from_string("from views.weight import render_weight_page\nrender_weight_page()",
                                  default_timeout=15)
        app.session_state.user = self.user
        return self.check(app)

    def check(self, app):
        app.run()
        self.assertFalse(app.exception, [e.message for e in app.exception])
        return app

    def click(self, app, key=None, label=None):
        button = app.button(key=key) if key else next(b for b in app.button if b.label == label)
        button.click()
        return self.check(app)

    def texts(self, app):
        return [element.value for element in (*app.markdown, *app.caption)]

    def test_cards_and_history_show_the_weigh_ins(self):
        texts = self.texts(self.open_page())
        cards = next(text for text in texts if "Current Weight" in text)
        self.assertIn("74.2 kg", cards)
        self.assertIn("1.8 kg overall", cards)  # 76.0 kg down to 74.2 kg
        yesterday = (TODAY - timedelta(days=1)).strftime("%b %d, %Y").replace(" 0", " ")
        self.assertIn(f"**{yesterday}**", texts)
        self.assertIn("Felt bloated", texts)
        self.assertIn("10 logged weigh-ins", " ".join(texts))

    def test_progress_check_compares_the_trend_with_the_plan(self):
        texts = " ".join(self.texts(self.open_page()))
        self.assertIn("Progress check", texts)
        self.assertIn("Trend measured from 10 weigh-ins over the last 27 days.", texts)

    @patch("views.weight.weight_progress.food_tips", return_value=(["Skip the evening cookies."], True))
    @patch("views.weight.weight_progress.check_progress", return_value={
        "status": "behind", "weigh_ins": 10, "days": 27,
        "actual_kg_per_week": 0.0, "expected_kg_per_week": -0.5,
    })
    def test_behind_plan_shows_tips_from_the_food_log(self, _check, tips):
        day = (TODAY - timedelta(days=1)).isoformat()
        db.add_food_entry(self.user["id"], day, "Snack", "Cookies", 300, 3, 40, 14)
        texts = " ".join(self.texts(self.open_page()))
        self.assertIn("your plan expects losing 0.5 kg a week", texts)
        self.assertIn("- Skip the evening cookies.", texts)
        self.assertIn("with tips written by AI", texts)
        summary = tips.call_args.args[0]
        self.assertEqual(summary["top_snacks"], ["cookies"])

    @patch("views.weight.weight_progress.check_progress", return_value={
        "status": "ahead", "weigh_ins": 10, "days": 27, "extra_kcal": 300,
        "actual_kg_per_week": -1.2, "expected_kg_per_week": -0.4,
    })
    def test_losing_too_fast_says_the_diet_is_not_followed(self, _check):
        day = (TODAY - timedelta(days=1)).isoformat()
        db.add_food_entry(self.user["id"], day, "Lunch", "Rice cakes", 120, 3, 25, 1)
        texts = " ".join(self.texts(self.open_page()))
        self.assertIn("about 300 kcal more a day", texts)
        self.assertIn("about 120 kcal a day", texts)
        self.assertIn("120 kcal a day", texts)
        self.assertIn("not following your diet", texts)

    def test_logging_a_weight_saves_it_and_shows_a_message_for_five_seconds(self):
        app = self.open_page()
        app.number_input[0].set_value(74.0)
        app.text_input[0].set_value("After a run")
        app = self.click(app, label="Log weight")
        latest = db.get_weight_entries(self.user["id"])[-1]
        self.assertEqual((latest["log_date"], latest["weight_kg"], latest["note"]),
                         (TODAY.isoformat(), 74.0, "After a run"))
        message = f"Logged 74.0 kg for {TODAY.strftime('%b %d, %Y')}."
        self.assertTrue(any(message in text for text in self.texts(app)))

        with patch("views.weight.time", return_value=time() + 10):  # ten seconds later
            self.check(app)
        self.assertFalse(any(message in text for text in self.texts(app)))

    def test_editing_a_weigh_in_saves_the_new_weight(self):
        entry_id = self.latest["id"]
        app = self.click(self.open_page(), key=f"weight_edit_{entry_id}")
        app.number_input(key=f"weight_edit_value_{entry_id}").set_value(73.0)
        app = self.click(app, label="Save")
        self.assertEqual(db.get_weight_entries(self.user["id"])[-1]["weight_kg"], 73.0)
        self.assertNotIn("Save", [button.label for button in app.button])  # the form closed

    def test_a_date_that_already_has_a_weigh_in_is_refused(self):
        entry_id = self.latest["id"]
        taken = date.fromisoformat(self.entries[-2]["log_date"])
        app = self.click(self.open_page(), key=f"weight_edit_{entry_id}")
        app.date_input(key=f"weight_edit_date_{entry_id}").set_value(taken)
        app = self.click(app, label="Save")
        self.assertIn("Another weigh-in is already logged for that date. Choose a different date.",
                      [error.value for error in app.error])
        self.assertEqual(db.get_weight_entries(self.user["id"]), self.entries)  # nothing changed

    def test_cancel_closes_the_edit_form(self):
        app = self.click(self.open_page(), key=f"weight_edit_{self.latest['id']}")
        app = self.click(app, label="Cancel")
        self.assertNotIn("Save", [button.label for button in app.button])

    def test_deleting_the_weigh_in_being_edited(self):
        entry_id = self.latest["id"]
        app = self.click(self.open_page(), key=f"weight_edit_{entry_id}")
        app = self.click(app, key=f"weight_delete_{entry_id}")
        self.assertEqual(len(db.get_weight_entries(self.user["id"])), 9)
        self.assertNotIn("Save", [button.label for button in app.button])

    def test_year_button_zooms_out_to_a_year_before_the_latest_weigh_in(self):
        app = self.open_page()
        app.button_group(key="weight_range_preset").set_value("1Y")
        start, end = self.check(app).session_state["weight_window"]
        self.assertEqual(end, date.fromisoformat(self.latest["log_date"]))
        self.assertLess(start, date.fromisoformat(self.entries[0]["log_date"]))

    def test_page_asks_for_onboarding_first(self):
        db.create_user("newuser", "secret1")
        self.user = db.check_login("newuser", "secret1")
        app = self.open_page()
        self.assertIn("Complete onboarding to start logging your weight.", [info.value for info in app.info])

    @patch.object(targets, "recalibrate", return_value=None)
    def test_page_explains_missing_targets(self, recalibrate):
        app = self.open_page()
        self.assertIn("Your nutrition targets are not available yet. Please check your profile.",
                      [info.value for info in app.info])


class ChartHelperTests(unittest.TestCase):
    def test_short_history_is_shown_whole(self):
        first, last = date(2026, 1, 1), date(2026, 1, 4)  # under a week of weigh-ins
        self.assertEqual(clamp_window(first, date(2026, 1, 3), first, last), (first, last))

    def test_month_button_shows_the_last_31_days(self):
        latest = date(2026, 3, 31)
        self.assertEqual(_preset_window("1M", date(2026, 1, 1), latest, latest), (date(2026, 3, 1), latest))

    def test_line_window_edge_cases(self):
        start, end = pd.Timestamp("2026-01-01"), pd.Timestamp("2026-01-10")
        empty = pd.DataFrame({"date": pd.to_datetime([]), "average": []})
        self.assertTrue(_line_window(empty, "average", start, end).empty)
        one = pd.DataFrame({"date": pd.to_datetime(["2026-01-05"]), "average": [80.0]})
        self.assertTrue(_line_window(one, "average", end, start).empty)  # ends before it starts
        # a single weigh-in is drawn as a flat line across the window
        self.assertEqual(list(_line_window(one, "average", start, end)["average"]), [80.0, 80.0, 80.0])


if __name__ == "__main__":
    unittest.main()