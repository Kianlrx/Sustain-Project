# Unit tests (black-box) for the Settings page: setting targets by hand and going back
# to automatic ones, saving personal details, changing the password, and the messages
# shown for missing or unusual profiles.
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from services import db, targets
from integration_services import PROFILE


class SettingsPageTests(unittest.TestCase):
    """A user who has finished the questionnaire (automatic targets: 1,828 kcal)."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db_path = patch.object(db, "DB_PATH", Path(folder.name) / "settings.db")
        db_path.start()
        self.addCleanup(db_path.stop)
        db.init_db()
        db.create_user("joe", "secret1")
        self.user = db.check_login("joe", "secret1")
        self.user_id = self.user["id"]
        db.save_profile(self.user_id, dict(PROFILE))

    def open_page(self):
        app = AppTest.from_string("from views.settings import render_settings_page\nrender_settings_page()",
                                  default_timeout=15)
        app.session_state.user = self.user
        return self.check(app)

    def check(self, app):
        app.run()
        self.assertFalse(app.exception, [e.message for e in app.exception])
        return app

    def click(self, app, label):
        next(button for button in app.button if button.label == label).click()
        return self.check(app)

    def number_box(self, app, label):
        return next(box for box in app.number_input if box.label == label)

    def test_targets_set_by_hand_are_kept_until_the_user_goes_back_to_automatic(self):
        app = self.open_page()
        self.number_box(app, "Calories (kcal)").set_value(2000)
        app = self.click(app, "Save my targets")
        chosen, manual = db.get_targets(self.user_id)
        self.assertEqual((chosen["calories"], bool(manual)), (2000, True))
        self.assertIn("Set by you.", [caption.value for caption in app.caption])
        self.assertTrue(any("You set your targets by hand" in info.value for info in app.info))

        app = self.click(app, "Go back to automatic targets")
        automatic, manual = db.get_targets(self.user_id)
        self.assertEqual((automatic["calories"], bool(manual)), (1828, False))
        self.assertIn("Calculated from your profile. Not medical advice.", [caption.value for caption in app.caption])

    def test_saving_details_updates_the_profile_and_targets(self):
        app = self.open_page()
        self.number_box(app, "Weight (kg)").set_value(80.0)
        next(box for box in app.text_input if box.label == "Other exclusions (comma separated)").set_value("coriander")
        self.click(app, "Save changes")
        profile = db.get_profile(self.user_id)
        self.assertEqual((profile["weight_kg"], profile["allergens"]), (80.0, ["coriander"]))
        self.assertEqual(profile["exercise_sessions"][0]["sessions_per_week"], 3)  # kept from the form
        self.assertGreater(db.get_targets(self.user_id)[0]["calories"], 1828)  # heavier, so more energy

    def test_invalid_details_are_not_saved(self):
        app = self.open_page()
        next(box for box in app.text_input if box.label == "Other exclusions (comma separated)").set_value("x" * 51)
        app = self.click(app, "Save changes")
        self.assertIn("Each other exclusion must be 50 characters or fewer.", [error.value for error in app.error])
        self.assertEqual(db.get_profile(self.user_id)["allergens"], [])

    def test_changing_the_password(self):
        app = self.open_page()
        attempts = [
            ("secret1", "abc", "The new password must be at least 6 characters."),
            ("wrong1", "newpass1", "Current password is wrong."),
        ]
        for current, new, message in attempts:
            with self.subTest(message):
                app.text_input(key="pw_current").set_value(current)
                app.text_input(key="pw_new").set_value(new)
                app = self.click(app, "Change password")
                self.assertIn(message, [error.value for error in app.error])

        app.text_input(key="pw_current").set_value("secret1")
        app.text_input(key="pw_new").set_value("newpass1")
        app = self.click(app, "Change password")
        self.assertIn("Password changed.", [success.value for success in app.success])
        self.assertIsNotNone(db.check_login("joe", "newpass1"))

    def test_page_asks_for_the_questionnaire_without_a_profile(self):
        db.create_user("newuser", "secret1")
        self.user = db.check_login("newuser", "secret1")
        app = self.open_page()
        self.assertIn("No saved profile yet. Complete the onboarding questionnaire first.",
                      [info.value for info in app.info])

    @patch.object(targets, "recalibrate", side_effect=ValueError("weight_kg must be a positive number"))
    def test_details_that_give_no_targets_can_still_be_fixed(self, recalibrate):
        app = self.open_page()
        self.assertTrue(any("(weight_kg must be a positive number)" in error.value for error in app.error))
        self.assertIn("Save changes", [button.label for button in app.button])  # the form is still there

    def test_profile_from_the_old_activity_scale_gets_a_note(self):
        old = {key: value for key, value in PROFILE.items() if key != "exercise_sessions"}
        db.save_profile(self.user_id, dict(old, activity_level="Moderate"))
        app = self.open_page()
        self.assertTrue(any("previous weekly activity scale" in info.value for info in app.info))


if __name__ == "__main__":
    unittest.main()