# Unit tests (black-box) for the last untested messages and buttons on the pages:
# app start-up and page routing, a sign-up edge case, the Dashboard, Insights and
# the Diary's empty Saved foods list.
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from services import db, targets
from services.tdee_engine import calculate_tdee
from views.dashboard import _profile_summary, _projection_markup
from integration_services import PROFILE

APP = str(Path(__file__).resolve().parents[1] / "app.py")


class PageTestCase(unittest.TestCase):
    """A user who has finished onboarding (targets not saved yet)."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db_path = patch.object(db, "DB_PATH", Path(folder.name) / "pages.db")
        db_path.start()
        self.addCleanup(db_path.stop)
        db.init_db()
        db.create_user("joe", "secret1")
        db.save_profile(db.check_login("joe", "secret1")["id"], dict(PROFILE), complete_onboarding=True)
        self.user = db.check_login("joe", "secret1")

    def open(self, script):
        app = AppTest.from_string(script, default_timeout=15)
        app.session_state.user = self.user
        return self.check(app)

    def check(self, app):
        app.run()
        self.assertFalse(app.exception, [e.message for e in app.exception])
        return app


class AppTests(PageTestCase):
    def test_missing_database_settings_are_reported(self):
        def no_secrets(key):
            raise db.StreamlitSecretNotFoundError("no secrets file")

        with patch.object(db, "DB_PATH", None), patch("services.db.secrets", SimpleNamespace(get=no_secrets)), \
                patch.dict(os.environ):
            os.environ.pop("DATABASE_URL", None)
            app = self.check(AppTest.from_file(APP, default_timeout=30))
        self.assertIn("Set DATABASE_URL in the environment or .streamlit/secrets.toml.",
                      [error.value for error in app.error])

    def test_page_requests_are_followed_and_unknown_pages_fall_back_to_the_diary(self):
        app = AppTest.from_file(APP, default_timeout=30)
        app.session_state.user = self.user
        app.session_state.navigation_target = "Weight"  # e.g. sent by a button on another page
        self.assertEqual(self.check(app).session_state["main_navigation"], "Weight")
        app.session_state.main_navigation = "Nowhere"
        self.assertEqual(self.check(app).session_state["main_navigation"], "Diary")

    @patch.object(db, "check_login", return_value=None)
    def test_new_account_that_cannot_sign_in_straight_away_is_told_to_log_in(self, check_login):
        app = self.check(AppTest.from_file(APP, default_timeout=30))
        app.text_input(key="reg_username").set_value("newuser")
        app.text_input(key="reg_password").set_value("secret1")
        next(button for button in app.button if button.label == "Sign up").click()
        app = self.check(app)
        self.assertIn("Your account was created, but automatic sign-in failed. Please log in.",
                      [error.value for error in app.error])


class DashboardTests(PageTestCase):
    PAGE = "from views.dashboard import render_dashboard_page\nrender_dashboard_page()"

    def test_edit_profile_opens_settings(self):
        app = self.open(self.PAGE)
        app.button(key="dashboard_edit").click()
        self.assertEqual(self.check(app).session_state["navigation_target"], "Settings")

    def test_trajectory_can_show_calories(self):
        app = self.open(self.PAGE)
        app.button_group(key="dashboard_trajectory_metric").set_value("Calories")
        next(button for button in app.button if button.label == "Apply").click()
        self.assertEqual(self.check(app).session_state["dashboard_metric"], "Calories")

    def test_page_asks_for_onboarding_first(self):
        db.create_user("newuser", "secret1")
        self.user = db.check_login("newuser", "secret1")
        app = self.open(self.PAGE)
        self.assertIn("Complete onboarding to create your personalized dashboard.", [info.value for info in app.info])

    @patch.object(targets, "recalibrate", return_value=None)
    def test_page_explains_missing_targets(self, recalibrate):
        app = self.open(self.PAGE)
        self.assertIn("Your nutrition targets are not available yet. Please check your profile.",
                      [info.value for info in app.info])

    def test_missing_measurements_are_handled(self):
        tdee = calculate_tdee(PROFILE)
        self.assertIn("Not provided", _profile_summary(dict(PROFILE, height_cm=None), tdee))
        self.assertIn("Add a current weight in Settings", _projection_markup(dict(PROFILE, weight_kg=None), -300))


class InsightsTests(PageTestCase):
    def test_averages_are_compared_with_targets_worked_out_from_the_profile(self):
        db.add_food_entry(self.user["id"], date.today().isoformat(), "Lunch", "Soup", 500, 30, 60, 15)
        app = self.open("from views.insights import render_insights_page\nrender_insights_page()")
        self.assertIn("Averages per logged day compared with your current targets.",
                      [caption.value for caption in app.caption])
        # everything was logged today, so "All" is a single day with no dates to slide
        app.button_group(key="insights_date_range").set_value("All")
        self.assertEqual(len(self.check(app).slider), 0)


class DiaryTests(PageTestCase):
    def test_empty_saved_foods_list_explains_itself(self):
        app = self.open("from views.diary import _render_saved_foods_dialog\n"
                        f"_render_saved_foods_dialog.__wrapped__({self.user['id']}, '2026-12-02')")
        self.assertIn("No saved foods yet. Foods you log will show up here.", [info.value for info in app.info])


if __name__ == "__main__":
    unittest.main()