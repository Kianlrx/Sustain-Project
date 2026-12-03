# Unit tests (black-box) for the Diary's "+ Add" menu and the dialogs it opens:
# Search food, Saved recipes, Saved foods and Custom food. To click buttons inside a
# dialog, the tests open it on its own through __wrapped__ (the function inside
# @st.dialog). USDA and the two browser components are faked.
import tempfile
import unittest
from itertools import chain, repeat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from services import db
from services.usda import USDAError
from views.diary import _meal_expanded_key

DAY = "2026-12-02"
TARGETS = dict(calories=2000, protein_g=130, carbs_g=220, fat_g=65)
# a USDA result as services/usda.py gives it: nutrition per 100 g
RICE = {"fdc_id": "1", "description": "Rice, white, cooked", "brand": "", "basis_grams": 100,
        "nutrients": {"calories": 130, "protein_g": 2.7, "carbs_g": 28, "fat_g": 0.3}}


class DialogTestCase(unittest.TestCase):
    """A temporary database with one user who has daily targets."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.start(patch.object(db, "DB_PATH", Path(folder.name) / "dialogs.db"))
        db.init_db()
        db.create_user("joe", "secret1")
        self.user = db.check_login("joe", "secret1")
        self.user_id = self.user["id"]
        db.save_targets(self.user_id, TARGETS, manual=True)
        # the search box and the amount box run in the browser, so they are faked
        self.autocomplete = self.start(patch("views.food_search.food_autocomplete", return_value=(None, None)))
        self.amount = self.start(patch("views.food_search.food_amount", return_value=SimpleNamespace(add=None)))
        self.search = self.start(patch("views.food_search.search_foods", return_value=[RICE]))

    def start(self, patcher):
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def open(self, script):
        app = AppTest.from_string(script, default_timeout=15)
        app.session_state.user = self.user
        app.session_state.diary_dialog_meal_slot = "Lunch"
        app.run()
        self.assertFalse(app.exception, [e.message for e in app.exception])
        return app

    def click(self, app, key):
        app.button(key=key).click().run()
        self.assertFalse(app.exception, [e.message for e in app.exception])
        return app

    def diary(self):
        return self.open("from views.diary import render_diary_page\nrender_diary_page()")


class AddMenuTests(DialogTestCase):
    def test_each_add_menu_option_opens_its_dialog(self):
        db.add_food_entry(self.user_id, "2026-12-01", "Breakfast", "Porridge", 350, 12, 55, 8)
        # menu button -> a widget that only that dialog has
        options = {
            "diary_add_lunch_food_c-blue": "close_food_search_dialog",
            "diary_add_lunch_saved_c-yellow": "close_saved_recipes_dialog",
            "diary_add_lunch_saved_foods_c-red": "saved_food_add_0",
            "diary_add_lunch_custom_c-green": "quick_log_lunch_name",
        }
        for menu_button, dialog_widget in options.items():
            with self.subTest(menu_button):
                app = self.click(self.diary(), menu_button)
                keys = [widget.key for widget in app.button] + [widget.key for widget in app.text_input]
                self.assertIn(dialog_widget, keys)

    def test_arrow_opens_a_meal(self):
        app = self.click(self.diary(), "diary_chevron_lunch")
        self.assertTrue(app.session_state[_meal_expanded_key("Lunch")])

    def test_diary_asks_for_the_questionnaire_before_there_are_targets(self):
        db.create_user("newuser", "secret1")
        self.user = db.check_login("newuser", "secret1")
        app = self.diary()
        self.assertIn("No targets yet. Complete the onboarding questionnaire first.",
                      [info.value for info in app.info])


class FoodSearchDialogTests(DialogTestCase):
    def food_dialog(self):
        return self.open("from views.food_search import render_food_search_dialog\n"
                         f"render_food_search_dialog.__wrapped__({self.user_id}, '{DAY}')")

    def search_for(self, query):
        # the search box reports the query once, then nothing on later reruns
        self.autocomplete.side_effect = chain([(query, None)], repeat((None, None)))
        return self.food_dialog()

    def test_search_shows_usda_matches(self):
        app = self.search_for("rice")
        self.search.assert_called_once_with("rice")
        self.assertIn("#### USDA matches", [text.value for text in app.markdown])
        self.assertIn('Results for "rice"', [caption.value for caption in app.caption])
        self.assertEqual(self.amount.call_args.kwargs["key"], "food_amount_preview_1")

    def test_food_is_logged_with_the_amount_entered(self):
        self.amount.return_value = SimpleNamespace(add=150)
        self.search_for("rice")
        entry, = db.get_food_entries(self.user_id, DAY)
        self.assertEqual((entry["food_name"], entry["meal_slot"], entry["quantity"], entry["quantity_unit"]),
                         ("Rice, white, cooked", "Lunch", 150, "g"))
        self.assertEqual(entry["calories"], 195)  # 130 kcal per 100 g

    def test_invalid_amount_is_not_logged(self):
        self.amount.return_value = SimpleNamespace(add=2.5)  # USDA foods are logged in whole grams
        app = self.search_for("rice")
        self.assertIn("Enter a valid amount before adding this food.", [error.value for error in app.error])
        self.assertEqual(db.get_food_entries(self.user_id, DAY), [])

    def test_usda_problem_is_shown(self):
        self.search.side_effect = USDAError("USDA FoodData Central could not be reached.")
        app = self.search_for("rice")
        self.assertIn("USDA FoodData Central could not be reached.", [error.value for error in app.error])

    def test_no_matches_are_explained(self):
        self.search.return_value = []
        app = self.search_for("zzzz")
        self.assertIn("No matching foods were found. Try a broader search.", [info.value for info in app.info])

    def test_picked_suggestion_is_logged_in_its_own_unit(self):
        porridge = {"id": "recent-Porridge", "description": "Porridge", "brand": "",
                    "basis_quantity": 1, "quantity_unit": "servings", "default_amount": 1,
                    "nutrients": {"calories": 350, "protein_g": 12, "carbs_g": 55, "fat_g": 8}}
        self.autocomplete.side_effect = chain([(None, porridge)], repeat((None, None)))
        self.amount.return_value = SimpleNamespace(add=0.5)
        self.food_dialog()
        entry, = db.get_food_entries(self.user_id, DAY)
        self.assertEqual((entry["quantity"], entry["quantity_unit"], entry["calories"]), (0.5, "servings", 175))

    def test_close_clears_the_search(self):
        app = self.click(self.search_for("rice"), "close_food_search_dialog")
        self.assertNotIn("#### USDA matches", [text.value for text in app.markdown])


class SavedRecipesDialogTests(DialogTestCase):
    def test_saved_recipe_is_listed_and_can_be_removed(self):
        db.save_recipe(self.user_id, 42, {"Name": "Lentil Stew", "Calories": 400})
        app = self.open("from views.food_search import render_saved_recipes_dialog\n"
                        f"render_saved_recipes_dialog.__wrapped__({self.user_id})")
        self.assertIn("**Lentil Stew**", [text.value for text in app.markdown])
        self.assertIn("400 kcal", [caption.value for caption in app.caption])

        app = self.click(app, "remove_saved_recipe_42")
        self.assertEqual(db.get_saved_recipes(self.user_id), [])
        self.assertIn("You haven't saved any recipes yet.", [info.value for info in app.info])
        self.click(app, "close_saved_recipes_dialog")


class SavedFoodsDialogTests(DialogTestCase):
    def test_food_logged_before_can_be_added_again(self):
        db.add_food_entry(self.user_id, "2026-12-01", "Breakfast", "Porridge", 350, 12, 55, 8)
        app = self.open("from views.diary import _render_saved_foods_dialog\n"
                        f"_render_saved_foods_dialog.__wrapped__({self.user_id}, '{DAY}')")
        self.assertIn("**Porridge**", [text.value for text in app.markdown])
        self.click(app, "saved_food_add_0")
        entry, = db.get_food_entries(self.user_id, DAY)
        self.assertEqual((entry["food_name"], entry["meal_slot"], entry["calories"]), ("Porridge", "Lunch", 350))


if __name__ == "__main__":
    unittest.main()