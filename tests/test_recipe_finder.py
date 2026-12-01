import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

from services import db, preference_parser, recipe_finder, recipe_search
from services.preference_parser import AIServiceError, default_filters

APP = str(Path(__file__).resolve().parents[1] / "app.py")

TARGETS = {"calories": 2000, "protein_g": 150, "carbs_g": 200, "fat_g": 60}

# every column the recipe database has after recipe_search.add_tags
DATABASE_COLUMNS = {
    "Vegetarian", "Vegan", "Keto", "SkillLevel", "Calories", "Keywords", "RecipeCategory", "Name", "CookTime",
    "ProteinContent", "CarbohydrateContent", "FatContent",
} | {recipe_search.free_column(allergen) for allergen in recipe_search.ALLERGEN_WORDS}
# keys in the query that are not one column, and what they search
EXTRA_KEYS = {"Keywords|RecipeCategory|Name", "exclude_words", "rank_boost_words"}


def recipe(recipe_id, name, parts, calories, protein=30.0, carbs=60.0, fat=15.0,
           category="One Dish Meal", keywords=(), cholesterol=0.0):
    return {
        "RecipeId": recipe_id, "Name": name, "RecipeCategory": category, "Keywords": list(keywords),
        "Images": [], "RecipeIngredientParts": parts, "RecipeIngredientQuantities": ["1"] * len(parts),
        "RecipeInstructions": ["Cook it."] * 3, "DatePublished": pd.Timestamp("2020-01-01", tz="UTC"),
        "Calories": calories, "ProteinContent": protein, "CarbohydrateContent": carbs, "FatContent": fat,
        "FiberContent": 5.0, "CholesterolContent": cholesterol,
    }


RECIPES = pd.DataFrame([
    recipe(1, "Chana Masala", ["chickpeas", "tomatoes", "garam masala"], 590, keywords=["Indian", "< 60 Mins"]),
    recipe(2, "Vindaloo Potatoes", ["potatoes", "cayenne", "chili"], 610, keywords=["Indian"]),
    recipe(3, "Paneer Tikka", ["paneer", "yogurt"], 600, keywords=["Indian"], cholesterol=60.0),
    recipe(4, "Dal Tadka", ["lentils", "cumin"], 400, category="Indian"),
    recipe(5, "Tofu Stir Fry", ["tofu", "broccoli"], 600, keywords=["Asian"]),
    recipe(6, "Big Lentil Curry", ["lentils", "coconut milk"], 1400, keywords=["Indian"]),
    recipe(7, "Creamy Vegetable Korma", ["cashews", "cauliflower"], 620, keywords=["Indian"]),
])


PROFILE = {
    "age": 25, "sex": "Male", "height_cm": 175, "weight_kg": 75, "body_fat_pct": None,
    "occupation_type": "Desk Job", "occupation_hours_per_workday": 8,
    "occupation_days_per_week": 5, "daily_steps": 5000, "exercise_sessions": [],
    "cooking_skill": "Advanced", "allergens": [], "diets": [],
    "fitness_goal": "Recomposition", "measurement_units": "Metric",
}


def make_database(folder):
    path = Path(folder) / "recipes.db"
    recipe_search.save_database(recipe_search.add_tags(RECIPES), db_path=path)
    return path


class SlotTests(unittest.TestCase):
    def test_default_split_is_30_30_30_10(self):
        self.assertEqual(recipe_finder.DEFAULT_SPLIT, {"Breakfast": 30, "Lunch": 30, "Dinner": 30, "Snack": 10})

    def test_default_slot_follows_time_of_day(self):
        self.assertEqual(recipe_finder.default_slot(8), "Breakfast")
        self.assertEqual(recipe_finder.default_slot(13), "Lunch")
        self.assertEqual(recipe_finder.default_slot(19), "Dinner")
        self.assertEqual(recipe_finder.default_slot(23), "Snack")

    def test_adjust_split_changes_one_slot_and_stays_in_range(self):
        split = recipe_finder.adjust_split(recipe_finder.DEFAULT_SPLIT, "Lunch", 5)
        self.assertEqual(split["Lunch"], 35)
        self.assertEqual(split["Dinner"], 30)
        self.assertEqual(recipe_finder.DEFAULT_SPLIT["Lunch"], 30)  # the default is not changed
        self.assertEqual(recipe_finder.adjust_split({"Snack": 0}, "Snack", -5)["Snack"], 0)
        self.assertEqual(recipe_finder.adjust_split({"Snack": 100}, "Snack", 5)["Snack"], 100)

    def test_slot_budget_is_share_of_daily_targets(self):
        budget = recipe_finder.slot_budget(TARGETS, recipe_finder.DEFAULT_SPLIT, "Dinner")
        self.assertEqual(budget, {"calories": 600, "protein_g": 45, "carbs_g": 60, "fat_g": 18})


class QueryTests(unittest.TestCase):
    def setUp(self):
        self.budget = recipe_finder.slot_budget(TARGETS, recipe_finder.DEFAULT_SPLIT, "Dinner")
        self.filters = default_filters("Dinner")
        self.filters.update(
            cuisines=["indian"], diets=["Vegan"], flavors=["creamy"],
            exclusions=["chili", "cayenne"], max_cook_minutes=60,
        )

    def test_query_only_uses_database_columns(self):
        query = recipe_finder.build_query(self.filters, self.budget, {"allergens": ["Peanuts"]})
        self.assertLessEqual(set(query) - EXTRA_KEYS, DATABASE_COLUMNS)
        self.assertEqual(set(query["exclude_words"]["columns"]) - DATABASE_COLUMNS,
                         {"RecipeIngredientParts", "RecipeInstructions"})

    def test_query_combines_craving_and_profile(self):
        profile = {"allergens": ["Peanuts", "mushroom"], "diets": ["Vegetarian"], "cooking_skill": "Beginner"}
        query = recipe_finder.build_query(self.filters, self.budget, profile)
        self.assertEqual(query["Vegan"], 1)
        self.assertEqual(query["Vegetarian"], 1)
        self.assertEqual(query["PeanutsFree"], 1)
        self.assertEqual(query["Keywords|RecipeCategory|Name"], ["Indian"])
        self.assertEqual(query["CookTime"], {"max_minutes": 63})
        self.assertEqual(query["exclude_words"]["words"], ["mushroom", "chili", "cayenne"])
        self.assertEqual(query["SkillLevel"], {"max": 1})
        self.assertEqual(query["Calories"], {"min": 570, "max": 630, "target": 600})
        self.assertTrue({"ProteinContent", "CarbohydrateContent", "FatContent"}.isdisjoint(query))
        self.assertEqual(query["rank_boost_words"], ["creamy"])

    def test_unknown_skill_and_missing_profile_are_safe(self):
        query = recipe_finder.build_query(default_filters(), self.budget, {"cooking_skill": "Chef"})
        self.assertEqual(query["SkillLevel"], {"max": 3})
        self.assertNotIn("Vegan", recipe_finder.build_query(default_filters(), self.budget, None))

    def test_nutrition_validation_adds_calories_from_all_macros(self):
        filters = {"calories": 200, "protein_g": 30, "carbs_g": 10, "fat_g": 5}
        self.assertIn("205 kcal", recipe_finder.nutrition_target_error(filters))
        self.assertIsNone(recipe_finder.nutrition_target_error(dict(filters, calories=205)))
        self.assertIsNone(recipe_finder.nutrition_target_error(dict(filters, calories=None)))

    def test_generated_targets_check_usda_calories_and_macro_ratios(self):
        query = recipe_finder.build_query(
            dict(default_filters(), calories=622, high_protein=True, low_fat=True), self.budget
        )
        misses = recipe_finder.generated_target_misses(
            {"Calories": 408, "ProteinContent": 33, "FatContent": 19}, query,
        )
        self.assertEqual(misses, ["408 kcal instead of about 622 kcal", "fat provided more than 30% of calories"])
        self.assertEqual(
            recipe_finder.generated_target_misses({"Calories": 622, "ProteinContent": 50, "FatContent": 16}, query),
            [],
        )


class SearchTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db_path = make_database(folder.name)
        self.budget = recipe_finder.slot_budget(TARGETS, recipe_finder.DEFAULT_SPLIT, "Dinner")

    def names(self, filters, profile=None):
        query = recipe_finder.build_query(filters, self.budget, profile)
        results, _ = recipe_finder.run_query(query, db_path=self.db_path)
        return [r["Name"] for r in results]

    def test_indian_vegan_not_spicy(self):
        filters = default_filters()
        filters.update(cuisines=["indian"], diets=["Vegan"], exclusions=["chili", "cayenne"])
        names = self.names(filters)
        # no paneer (not vegan), no vindaloo (spicy), no tofu stir fry (not Indian)
        self.assertNotIn("Paneer Tikka", names)
        self.assertNotIn("Vindaloo Potatoes", names)
        self.assertNotIn("Tofu Stir Fry", names)
        self.assertIn("Chana Masala", names)
        self.assertIn("Dal Tadka", names)  # Indian by its category

    def test_closest_to_budget_comes_first(self):
        filters = default_filters()
        filters["cuisines"] = ["indian"]
        names = self.names(filters)
        self.assertIn(names[0], ["Chana Masala", "Paneer Tikka", "Vindaloo Potatoes"])
        self.assertNotIn("Big Lentil Curry", names)  # far too big for one dinner

    def test_macros_do_not_filter_or_rank_recipes(self):
        candidates = pd.DataFrame([
            recipe(1, "Close calorie match", ["tofu"], 600, protein=5, carbs=100, fat=20),
            recipe(2, "Wider calorie match", ["tofu"], 630, protein=45, carbs=60, fat=18),
        ])
        recipe_search.save_database(recipe_search.add_tags(candidates), db_path=self.db_path)
        query = recipe_finder.build_query(default_filters(), self.budget)
        results, widened = recipe_finder.run_query(query, db_path=self.db_path)
        self.assertEqual([row["RecipeId"] for row in results], [1, 2])
        self.assertFalse(widened)

    @patch("services.preference_parser.request_filters", return_value={"calories": 300, "protein_g": 60})
    def test_numeric_craving_targets_override_default_budget(self, parse):
        candidates = pd.DataFrame([
            recipe(1, "Requested nutrition", ["tofu"], 300, protein=60, carbs=5, fat=2),
            recipe(2, "Too little protein", ["tofu"], 300, protein=30),
            recipe(3, "Too many calories", ["tofu"], 360, protein=60),
        ])
        recipe_search.save_database(recipe_search.add_tags(candidates), db_path=self.db_path)
        prompt = "I want a meal with 60g protein and 300kcals"
        filters = preference_parser.parse_preferences(prompt, "Dinner")
        parse.assert_called_once_with(prompt)
        query = recipe_finder.build_query(filters, self.budget)
        results, widened, matches = recipe_finder.search(query, self.budget, self.db_path)
        self.assertEqual([row["RecipeId"] for row in results], [1])
        self.assertFalse(widened)
        self.assertEqual(matches, 1)
        self.assertEqual(recipe_finder.generation_budget(self.budget, query), {"calories": 300, "protein_g": 60})

    def test_requested_macro_shares_apply_even_to_wider_calorie_matches(self):
        candidates = pd.DataFrame([
            recipe(1, "Within every threshold", ["tofu"], 600, protein=45, carbs=38.9, fat=20),
            recipe(2, "Protein just below", ["tofu"], 600, protein=44.9, carbs=30, fat=10),
            recipe(3, "Carbs at the limit", ["tofu"], 600, protein=50, carbs=39, fat=10),
            recipe(4, "Fat just above", ["tofu"], 600, protein=50, carbs=30, fat=20.1),
            recipe(5, "Wider calorie match", ["tofu"], 660, protein=50, carbs=30, fat=22),
        ])
        recipe_search.save_database(recipe_search.add_tags(candidates), db_path=self.db_path)
        filters = dict(default_filters(), high_protein=True, low_carb=True, low_fat=True)
        self.assertEqual(self.names(filters), ["Within every threshold", "Wider calorie match"])

    def test_low_effort_caps_search_at_beginner(self):
        filters = dict(default_filters(), low_effort=True)
        query = recipe_finder.build_query(filters, self.budget, {"cooking_skill": "Advanced"})
        self.assertEqual(query["SkillLevel"], {"max": 1})

    def test_flavour_word_pushes_recipe_up(self):
        filters = default_filters()
        filters.update(cuisines=["indian"], flavors=["creamy"])
        self.assertEqual(self.names(filters)[0], "Creamy Vegetable Korma")

    def test_fit_label(self):
        query = recipe_finder.build_query(default_filters(), self.budget)
        self.assertEqual(recipe_finder.fit_label({"Calories": 610}, query), "On budget")
        self.assertEqual(recipe_finder.fit_label({"Calories": 400}, query), "200 kcal under")
        self.assertEqual(recipe_finder.fit_label({"Calories": 900}, query), "300 kcal over")

    def test_database_ready(self):
        self.assertTrue(recipe_finder.database_ready(self.db_path))
        self.assertFalse(recipe_finder.database_ready(self.db_path.with_name("missing.db")))


class ThresholdTests(unittest.TestCase):
    """SCRUM-30: what counts as a good enough match for the meal."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db_path = make_database(folder.name)
        # the test recipes have 30g protein, 60g carbs and 15g fat
        self.budget = {"calories": 600, "protein_g": 30, "carbs_g": 60, "fat_g": 15}

    def test_calories_within_10_percent_and_macros_within_15_percent(self):
        good = {"Calories": 655, "ProteinContent": 34, "CarbohydrateContent": 52, "FatContent": 17}
        self.assertTrue(recipe_finder.passes_threshold(good, self.budget))
        self.assertFalse(recipe_finder.passes_threshold({**good, "Calories": 670}, self.budget))
        self.assertFalse(recipe_finder.passes_threshold({**good, "ProteinContent": 35}, self.budget))

    def test_keto_and_asked_for_macros_are_not_held_to_the_budget(self):
        low_carb = {"Calories": 600, "ProteinContent": 30, "CarbohydrateContent": 5, "FatContent": 40}
        self.assertFalse(recipe_finder.passes_threshold(low_carb, self.budget))
        self.assertTrue(recipe_finder.passes_threshold(low_carb, self.budget, {"Keto": 1}))
        self.assertFalse(recipe_finder.passes_threshold({**low_carb, "ProteinContent": 10}, self.budget, {"Keto": 1}))
        self.assertTrue(recipe_finder.passes_threshold(low_carb, self.budget, {"macro_preferences": {"low_carb": True}}))

    def test_find_matches_uses_the_threshold(self):
        filters = default_filters()
        filters.update(cuisines=["indian"])
        query = recipe_finder.build_query(filters, self.budget)
        names = [r["Name"] for r in recipe_finder.find_matches(query, self.budget, self.db_path)]
        self.assertEqual(set(names), {"Chana Masala", "Vindaloo Potatoes", "Paneer Tikka", "Creamy Vegetable Korma"})

    def test_no_match_when_macros_are_far_off(self):
        budget = {**self.budget, "protein_g": 60}
        query = recipe_finder.build_query(default_filters(), budget)
        self.assertEqual(recipe_finder.find_matches(query, budget, self.db_path), [])
        results, _, matches = recipe_finder.search(query, budget, self.db_path)
        self.assertEqual(matches, 0)
        self.assertTrue(results)  # the closest recipes are still shown

    def test_search_puts_matches_first(self):
        budget = {**self.budget, "calories": 400}
        query = recipe_finder.build_query(default_filters(), budget)
        results, _, matches = recipe_finder.search(query, budget, self.db_path)
        self.assertEqual(matches, 1)
        self.assertEqual(results[0]["Name"], "Dal Tadka")
        self.assertEqual(len({r["RecipeId"] for r in results}), len(results))

    def test_each_request_is_logged(self):
        with self.assertLogs(recipe_finder.request_log, "INFO") as logs:
            recipe_finder.log_request("Dinner", "curry", 3)
            recipe_finder.log_request("Dinner", "curry", 0)
        self.assertIn("matched from the dataset", logs.output[0])
        self.assertIn("sent to the AI generator", logs.output[1])


AI_RECIPE = {
    "RecipeId": "ai-test", "Name": "Lentil Bowl", "RecipeCategory": "Dinner", "CookTime": "PT20M", "Keywords": [],
    "RecipeIngredientQuantities": ["100 g"], "RecipeIngredientParts": ["lentils"],
    "RecipeInstructions": ["Boil the lentils."], "IngredientGrams": [170], "IngredientUSDANames": ["Lentils, raw"],
    "Calories": 600.0, "ProteinContent": 45.0,
    "CarbohydrateContent": 60.0, "FatContent": 18.0, "FiberContent": 8.0, "CholesterolContent": 0.0,
    "Source": "AI", "Verified": False,
}


class FindRecipePageTests(unittest.TestCase):
    """The page itself, clicked through like a user would."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for target, path in [(db, Path(folder.name) / "app.db"), (recipe_search, make_database(folder.name))]:
            patcher = patch.object(target, "DB_PATH", path)
            patcher.start()
            self.addCleanup(patcher.stop)
        no_ai = patch.dict("os.environ", {"GROQ_API_KEY": ""})
        no_ai.start()
        self.addCleanup(no_ai.stop)
        db.init_db()
        db.create_user("joe", "secret1")
        user_id = db.check_login("joe", "secret1")["id"]
        db.save_profile(user_id, PROFILE)
        db.mark_onboarding_complete(user_id)

        self.app = AppTest.from_file(APP, default_timeout=30)
        self.app.run()
        self.app.text_input(key="login_username").set_value("joe")
        self.app.text_input(key="login_password").set_value("secret1")
        self.click(next(b for b in self.app.button if b.label == "Log in"))

    def click(self, button):
        button.click().run()
        self.assertFalse(self.app.exception, [e.message for e in self.app.exception])

    def test_header_button_opens_page_and_finds_recipes(self):
        self.click(self.app.button(key="diary_request_meal"))
        self.assertEqual(self.app.title[0].value, "Find a recipe")

        submission = SimpleNamespace(search={
            "craving": "Indian food",
            "slot": "Dinner",
            "split": {**recipe_finder.DEFAULT_SPLIT, "Dinner": 35},
        })
        with patch("views.find_recipe._search_form", return_value=submission):
            self.app.run()
            self.assertFalse(self.app.exception)
        state = self.app.session_state["recipe_finder"]
        self.assertEqual(state["slot"], "Dinner")
        self.assertTrue(state["results"])
        cards = lambda: [c for c in self.app.get("html") if 'class="finder-result-name"' in c.proto.body]
        self.assertEqual(len(cards()), min(5, len(state["results"])))
        if len(state["results"]) > 5:
            self.click(self.app.button(key="finder_show_more"))
            self.assertEqual(len(cards()), min(10, len(state["results"])))

        # no AI key in tests, so asking for an AI recipe explains why it can't
        self.click(self.app.button(key="finder_generate"))
        self.assertIn("GROQ_API_KEY", self.app.warning[0].value)

        self.click(self.app.button(key="finder_back"))
        self.assertNotIn("meal_request", self.app.session_state)

    def search_for(self, craving):
        self.click(self.app.button(key="diary_request_meal"))
        submission = SimpleNamespace(search={"craving": craving, "slot": "Dinner", "split": recipe_finder.DEFAULT_SPLIT})
        with patch("views.find_recipe._search_form", return_value=submission):
            self.app.run()
        self.assertFalse(self.app.exception, [e.message for e in self.app.exception])

    @patch.dict("os.environ", {"GROQ_API_KEY": "test-key"})
    @patch("services.preference_parser.request_filters", return_value={
        "calories": 622, "high_protein": True, "low_fat": True, "cuisines": ["Indian"],
    })
    @patch("services.recipe_finder.search", return_value=([], False, 0))
    @patch("services.recipe_generator.generate_recipe", return_value=AI_RECIPE)
    @patch("services.recipe_verifier.verify_recipe")
    @patch("services.preference_parser.ask_model", return_value={
        "steps": [
            {"direction": "Simmer the lentils in the pan until tender.", "ingredient_ids": [1]},
            {"direction": "Serve warm.", "ingredient_ids": []},
        ],
    })
    def test_generation_shows_recipe_when_usda_cannot_match_an_ingredient(self, rewrite, verify, generate, _search, _parse):
        reason = "No USDA match for low-fat paneer, so this uses the AI's estimate."
        verify.return_value = dict(AI_RECIPE, Verification={
            "status": "unverified", "label": "Not verified", "reason": reason, "ingredients": [],
        })
        self.search_for("high protein low fat indian food")
        generate.assert_called_once()
        verify.assert_called_once()
        rewrite.assert_called_once()
        self.assertIn("AI recipe for you", [heading.value for heading in self.app.subheader])
        self.assertIn(reason, [caption.value for caption in self.app.caption])

    @patch("services.preference_parser.request_filters", return_value={"protein_g": 100, "calories": 200})
    @patch("services.recipe_finder.search")
    @patch("services.recipe_generator.generate_recipe")
    def test_impossible_nutrition_targets_show_error_before_search(self, generate, search, _parse):
        self.search_for("A recipe with 100g protein and 200kcals")
        self.assertIn("100 g of protein at 4 kcal per gram", self.app.error[0].value)
        self.assertIn("400 kcal", self.app.error[0].value)
        self.assertIn("200 kcal", self.app.error[0].value)
        search.assert_not_called()
        generate.assert_not_called()

    @patch.dict("os.environ", {"GROQ_API_KEY": "test-key"})
    @patch("services.preference_parser.request_filters", return_value=default_filters("Dinner"))
    @patch("services.recipe_generator.generate_recipe", return_value=dict(
        AI_RECIPE,
        RecipeIngredientParts=["lentils", "water"],
        RecipeIngredientQuantities=["170 g", "50 ml"],
        IngredientGrams=[170, 50],
        IngredientUSDANames=["Lentils, raw", "water"],
    ))
    @patch("services.recipe_verifier.usda.search_raw_foods", return_value=[{
        "fdcId": 1, "description": "Lentils, raw",
        "foodNutrients": [{"nutrientId": 1008, "value": 352}, {"nutrientId": 1003, "value": 25}],
    }])
    @patch("services.recipe_verifier.preference_parser.ask_model", side_effect=AIServiceError("no AI in tests"))
    def test_no_match_makes_an_ai_recipe_by_itself(self, _match, _usda, generate, _filters):
        def model_answer(_system, _prompt, schema, *_args, **_kwargs):
            if schema == "final_recipe_steps":
                return {
                    "steps": [
                        {"direction": "Bring the water to a boil.", "ingredient_ids": [2]},
                        {"direction": "Add the lentils and simmer until tender.", "ingredient_ids": [1]},
                    ],
                }
            raise AIServiceError("no AI match in tests")

        _match.side_effect = model_answer
        user_id = db.check_login("joe", "secret1")["id"]
        log_date = date(2025, 1, 15)
        self.app.date_input(key=f"diary_date_picker_{user_id}").set_value(log_date).run()
        # the test recipes have 30g protein, far from this meal's 45g budget, so nothing matches
        self.search_for("lentils")
        generate.assert_called_once()
        self.assertEqual(self.app.session_state["recipe_finder"]["matches"], 0)
        self.assertIn("AI recipe for you", [s.value for s in self.app.subheader])
        # the AI recipe was checked against USDA and now shows USDA's numbers
        generated = self.app.session_state["recipe_finder"]["generated"]
        self.assertIn(generated["Verification"]["status"], ["verified", "adjusted"])
        self.assertEqual(generated["Verification"]["ingredients"][0]["usda_food"], "Lentils, raw")
        self.assertEqual(generated["Verification"]["ai_estimate"]["calories"], 600.0)

        with patch("services.preference_parser.ask_model", return_value={"alternatives": [
            {"name": "lentils", "quantity": "170 g", "note": "Cook as written."},
            {"name": "split peas", "quantity": "170 g", "note": "Simmer until tender."},
        ]}) as suggest:
            self.click(self.app.button(key="finder_substitutes_ai-test_0"))
        self.assertEqual(suggest.call_args.args[2], "ingredient_substitutes")
        self.assertIn("170 g split peas", [item.value for item in self.app.text])
        self.assertNotIn("170 g lentils", [item.value for item in self.app.text])

        self.click(self.app.button(key="finder_save_generated"))
        saved_button = self.app.button(key="finder_save_generated")
        self.assertEqual(saved_button.label, "Recipe Saved")
        self.assertEqual(db.get_saved_recipes(user_id)[0]["Name"], "Lentil Bowl")

        self.click(saved_button)
        self.assertEqual(self.app.button(key="finder_save_generated").label, "Save recipe")
        self.assertEqual(db.get_saved_recipes(user_id), [])

        self.click(self.app.button(key="finder_add_to_diary"))
        self.assertNotIn("meal_request", self.app.session_state)
        self.assertTrue(self.app.session_state["diary_meal_expanded_dinner"])
        self.assertEqual(self.app.date_input(key=f"diary_date_picker_{user_id}").value, log_date)
        entries = db.get_food_entries(user_id, log_date.isoformat())
        self.assertEqual(
            [(entry["meal_slot"], entry["food_name"], entry["quantity_unit"]) for entry in entries],
            [("Dinner", "lentils", "g"), ("Dinner", "water", "g")],
        )
        lentils, water = generated["IngredientGrams"]
        self.assertAlmostEqual(entries[0]["quantity"], lentils)
        self.assertEqual(entries[1]["quantity"], water)
        self.assertEqual(water, 50)
        self.assertIn(f"{lentils:g} g lentils", generated["RecipeInstructions"][1])
        self.assertEqual([entry["calories"] for entry in entries], [round(lentils * 3.52), 0])

    @patch.dict("os.environ", {"GROQ_API_KEY": "test-key"})
    @patch("services.preference_parser.request_filters", return_value=default_filters("Dinner"))
    @patch("services.recipe_generator.generate_recipe",
           side_effect=AIServiceError("Timed out."))
    def test_ai_failure_shows_a_message(self, generate, _filters):
        self.search_for("lentils")
        self.assertIn("Could not make an AI recipe", self.app.warning[0].value)
        self.assertTrue(self.app.session_state["recipe_finder"]["results"])

    def test_add_menu_opens_page_for_that_meal(self):
        self.click(self.app.button(key="diary_add_lunch_recipe_c-purple"))
        self.assertEqual(self.app.title[0].value, "Find a recipe")
        self.assertEqual(self.app.session_state["meal_request"]["slot"], "Lunch")


if __name__ == "__main__":
    unittest.main()
