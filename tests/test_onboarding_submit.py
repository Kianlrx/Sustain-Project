# Unit tests (black-box) for what happens when the onboarding questionnaire is sent:
# incomplete or tampered answers are refused, and answers that fail a check send the
# user back to the right step. The questionnaire runs in the browser, so the tests
# fake it sending the answers. Also a few edge cases of the onboarding helpers.
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import streamlit as st
from streamlit.testing.v1 import AppTest

from services import db
from views.onboarding import (
    _ANSWER_DEFAULTS, _collect_profile, _convert_measurement_value, _truncate_input_value,
)

ANSWERS = dict(_ANSWER_DEFAULTS)  # every answer filled in and valid


class SubmitTests(unittest.TestCase):
    """A signed-up user who hasn't finished onboarding."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db_path = patch.object(db, "DB_PATH", Path(folder.name) / "onboarding.db")
        db_path.start()
        self.addCleanup(db_path.stop)
        db.init_db()
        db.create_user("joe", "secret1")
        self.user = db.check_login("joe", "secret1")

    def submit(self, answers):
        """Open the page with the questionnaire faked to send these answers once."""
        def questionnaire(**kwargs):
            st.session_state.onboarding_questionnaire = SimpleNamespace(submit=answers)
            kwargs["on_submit_change"]()

        with patch("views.onboarding._questionnaire", side_effect=questionnaire):
            app = AppTest.from_string("from views.onboarding import render_onboarding_page\n"
                                      "render_onboarding_page()", default_timeout=15)
            app.session_state.user = self.user
            app.run()
        self.assertFalse(app.exception, [e.message for e in app.exception])
        return app

    def test_nothing_sent_yet_changes_nothing(self):
        app = self.submit(None)
        self.assertNotIn("onboarding_feedback", app.session_state)
        self.assertIsNone(db.get_profile(self.user["id"]))

    def test_incomplete_or_tampered_answers_are_refused(self):
        bad_answers = {
            "an answer is missing": {key: value for key, value in ANSWERS.items() if key != "ob_age"},
            "age is text": dict(ANSWERS, ob_age="25"),
            "goal is not an option": dict(ANSWERS, fitness_goal="Bulking"),
            "allergen is not an option": dict(ANSWERS, allergens=["Chocolate"]),
            "age is out of range": dict(ANSWERS, ob_age=12),
        }
        for problem, answers in bad_answers.items():
            with self.subTest(problem):
                feedback = self.submit(answers).session_state["onboarding_feedback"]
                self.assertEqual((feedback["step"], feedback["errors"]), (0, ["Check your answers and try again."]))
                self.assertIsNone(db.get_profile(self.user["id"]))

    def test_failed_check_returns_to_its_step_with_the_answers_kept(self):
        answers = dict(ANSWERS, daily_steps_option="Custom amount", custom_daily_steps_input="lots")
        feedback = self.submit(answers).session_state["onboarding_feedback"]
        self.assertEqual(feedback["step"], 1)  # step 2 (Lifestyle & Goals), counted from 0
        self.assertEqual(feedback["errors"], ["Custom daily steps must be a whole number."])
        self.assertEqual((feedback["answers"], feedback["attempt"]), (answers, 1))
        self.assertIsNone(db.get_profile(self.user["id"]))


class HelperTests(unittest.TestCase):
    def test_converting_to_the_same_units_keeps_the_value(self):
        self.assertEqual(_convert_measurement_value("175", "height", "Metric", "Metric"), "175.00")

    def test_unknown_measurement_cannot_be_converted(self):
        with self.assertRaises(ValueError):
            _convert_measurement_value("175", "volume", "Metric", "Imperial")

    def test_text_that_is_not_a_number_is_left_as_typed(self):
        self.assertEqual(_truncate_input_value("abc"), "abc")

    def test_bad_weight_and_body_fat_are_reported_on_step_1(self):
        cases = {
            "Weight (kg) must be between 30 and 300.": dict(ANSWERS, weight_kg="1000"),
            "Body Fat % must be between 3 and 80.": dict(ANSWERS, ob_use_body_fat=True, body_fat_pct_input="95"),
        }
        for message, answers in cases.items():
            with self.subTest(message):
                profile, errors = _collect_profile(answers)
                self.assertIsNone(profile)
                self.assertEqual(errors[1], [message])


if __name__ == "__main__":
    unittest.main()