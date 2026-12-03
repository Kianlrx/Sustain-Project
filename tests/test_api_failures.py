# Unit tests (black-box) for the API Failure Handling & Fallbacks stories.
# Story 1: the AI is asked once more when it times out or sends back something that
# isn't valid JSON, and the user is told what they can do if that fails too.
# Story 2: a recipe USDA couldn't check is never shown as verified (the checking itself
# is tested in integration_services.py).
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from streamlit.testing.v1 import AppTest

from services import db, recipe_finder, recipe_generator, recipe_search
from services.preference_parser import API_URL, AIServiceError, default_filters
from test_recipe_finder import AI_RECIPE, PROFILE, make_database
from test_recipe_generator import groq_answer, model_recipe

APP = str(Path(__file__).resolve().parents[1] / "app.py")
BUDGET = {"calories": 600, "protein_g": 45, "carbs_g": 60, "fat_g": 18}
QUERY = recipe_finder.build_query(default_filters("Dinner"), BUDGET)


def not_json():
    # Groq's reply arrives, but the model's answer inside it isn't valid JSON
    response = MagicMock()
    response.read.return_value = json.dumps({"choices": [{"message": {"content": "{not json"}}]}).encode()
    response.__enter__.return_value = response
    return response


@patch.dict(os.environ, {"GROQ_API_KEY": "test-key"})
@patch("services.preference_parser.time.sleep")  # don't really wait in tests
@patch("services.preference_parser.urlopen")
class RetryTests(unittest.TestCase):
    def generate(self):
        return recipe_generator.generate_recipe("chickpeas", "Dinner", BUDGET, QUERY)

    def test_timeout_or_invalid_json_gets_one_more_try(self, urlopen, sleep):
        for problem, first_answer in [("timeout", TimeoutError()), ("invalid JSON", not_json())]:
            with self.subTest(problem):
                urlopen.reset_mock()
                urlopen.side_effect = [first_answer, groq_answer(model_recipe())]
                with self.assertLogs("services.recipe_generator", "WARNING"):
                    self.assertEqual(self.generate()["Name"], "Chickpea Curry")
                self.assertEqual(urlopen.call_count, 2)
                self.assertEqual(urlopen.call_args.kwargs["timeout"], recipe_generator.TIMEOUT_SECONDS)

    def test_gives_up_after_one_more_try(self, urlopen, sleep):
        failures = [
            ("two timeouts", TimeoutError(), TimeoutError()),
            ("two invalid answers", not_json(), not_json()),
            ("a timeout, then an invalid answer", TimeoutError(), not_json()),
        ]
        for problem, first, second in failures:
            with self.subTest(problem):
                urlopen.reset_mock()
                urlopen.side_effect = [first, second, groq_answer(model_recipe())]
                with self.assertRaises(AIServiceError):
                    self.generate()
                self.assertEqual(urlopen.call_count, 2)  # the third answer is never asked for

    def test_refused_request_is_not_retried(self, urlopen, sleep):
        urlopen.side_effect = HTTPError(API_URL, 401, "Unauthorized", {}, None)  # e.g. a wrong key
        with self.assertRaises(AIServiceError):
            self.generate()
        urlopen.assert_called_once()

    @patch("services.preference_parser.ask_model")
    def test_cooking_directions_also_get_one_more_try(self, ask, urlopen, sleep):
        timeout = AIServiceError("Could not get an answer from the AI service.")
        timeout.__cause__ = TimeoutError()
        steps = {"steps": [
            {"direction": "Heat the oil.", "ingredient_ids": [2]},
            {"direction": "Simmer the chickpeas in the hot oil.", "ingredient_ids": [1]},
        ]}
        recipe = recipe_generator.to_recipe(model_recipe(), "Dinner")
        ask.side_effect = [timeout, steps]
        with self.assertLogs("services.recipe_generator", "WARNING"):
            final = recipe_generator.write_final_steps(recipe, QUERY)
        self.assertIn("(1 tbsp olive oil)", final["RecipeInstructions"][0])

        ask.side_effect = [timeout, timeout, steps]
        with self.assertRaises(AIServiceError):
            recipe_generator.write_final_steps(recipe, QUERY)
        self.assertEqual(ask.call_count, 4)  # two calls each time


@patch.dict(os.environ, {"GROQ_API_KEY": "test-key"})
@patch("services.preference_parser.request_filters", return_value=default_filters("Dinner"))
class FailurePageTests(unittest.TestCase):
    """Find a Recipe, opened from the Diary by a signed-in user."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for target, path in [(db, Path(folder.name) / "app.db"), (recipe_search, make_database(folder.name))]:
            patcher = patch.object(target, "DB_PATH", path)
            patcher.start()
            self.addCleanup(patcher.stop)
        db.init_db()
        db.create_user("joe", "secret1")
        db.save_profile(db.check_login("joe", "secret1")["id"], PROFILE, complete_onboarding=True)
        self.app = AppTest.from_file(APP, default_timeout=30)
        self.app.session_state.user = db.check_login("joe", "secret1")
        self.check()
        self.app.button(key="diary_request_meal").click()
        self.check()

    def check(self):
        self.app.run()
        self.assertFalse(self.app.exception, [e.message for e in self.app.exception])

    def search(self):
        submission = SimpleNamespace(search={"craving": "lentils", "slot": "Dinner", "split": recipe_finder.DEFAULT_SPLIT})
        with patch("views.find_recipe._search_form", return_value=submission):
            self.check()

    def test_failed_ai_recipe_says_what_to_do_and_can_be_tried_again(self, _filters):
        # nothing in the test recipes fits this meal, so the AI is asked straight away
        with patch("services.recipe_generator.generate_recipe",
                   side_effect=AIServiceError("Could not get an answer from the AI service.")):
            self.search()
        warning = self.app.warning[0].value
        self.assertIn("Could not get an answer from the AI service.", warning)
        self.assertIn("Press Generate Custom AI Recipe to try again or pick one of the matches below.", warning)
        self.assertTrue(self.app.session_state["recipe_finder"]["results"])  # dataset recipes are still there

        checked = dict(AI_RECIPE, Verification={
            "status": "verified", "label": "Verified", "reason": "USDA calories are within 10% of this meal's budget.",
            "ingredients": [],
        })
        with patch("services.recipe_generator.generate_recipe", return_value=AI_RECIPE), \
                patch("services.recipe_verifier.verify_recipe", return_value=checked), \
                patch("services.recipe_generator.write_final_steps", side_effect=lambda recipe, *args, **kwargs: recipe):
            self.app.button(key="finder_generate").click()
            self.check()
        self.assertIn("AI recipe for you", [heading.value for heading in self.app.subheader])
        self.assertEqual(len(self.app.warning), 0)

    def test_recipe_usda_could_not_check_is_not_shown_as_verified(self, _filters):
        reason = "No USDA match for lentils, so this uses the AI's estimate."
        unchecked = dict(AI_RECIPE, Verification={
            "status": "unverified", "label": "Not verified", "reason": reason,
            "ingredients": [{"ingredient": "lentils", "grams": 170, "usda_food": "No match",
                             "calories": None, "nutrients": None}],
            "ai_estimate": {"calories": 600.0, "protein_g": 45.0, "carbs_g": 60.0, "fat_g": 18.0},
        })
        with patch("services.recipe_generator.generate_recipe", return_value=AI_RECIPE), \
                patch("services.recipe_verifier.verify_recipe", return_value=unchecked), \
                patch("services.recipe_generator.write_final_steps", side_effect=lambda recipe, *args, **kwargs: recipe):
            self.search()
        badges = [text.value for text in self.app.markdown if "-badge[" in text.value]
        self.assertEqual(len(badges), 1)
        self.assertIn("Not verified", badges[0])
        self.assertNotIn("green-badge", badges[0])
        self.assertIn(reason, [caption.value for caption in self.app.caption])
        self.assertIn("No match", [text.value for text in self.app.text])  # the ingredient is flagged

if __name__ == "__main__":
    unittest.main()