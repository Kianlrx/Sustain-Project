# Unit tests (black-box) for service code the coverage report showed was untested:
# mostly error handling, the Supabase connection path and the recipe data cleaning.
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

import pandas as pd
import psycopg

from services import (
    db, food_autocomplete, food_data, preference_parser, recipe_search, targets,
    tdee_engine as tdee, usda,
)

BASE = {
    "age": 30, "sex": "Male", "height_cm": 180, "weight_kg": 80, "body_fat_pct": None,
    "occupation_type": "Desk Job", "daily_steps": 6000, "exercise_sessions": [],
}


class DatabaseTestCase(unittest.TestCase):
    """Gives each test its own empty SQLite database and a signed-up user."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db_path = patch.object(db, "DB_PATH", Path(folder.name) / "gaps.db")
        db_path.start()
        self.addCleanup(db_path.stop)
        db.init_db()
        db.create_user("joe", "secret1")
        self.user_id = db.check_login("joe", "secret1")["id"]


class FakePostgres:
    """Stands in for a Supabase connection and records the SQL it is sent."""

    def __init__(self):
        self.sql = []

    def __enter__(self):
        return self

    def __exit__(self, *error):
        return False

    def execute(self, query, params=None):
        self.sql.append(query)
        return self

    def fetchall(self):
        return []


class SupabaseConnectionTests(unittest.TestCase):
    def test_database_url_comes_from_the_environment(self):
        with patch.dict(os.environ, {"DATABASE_URL": "postgresql://from-env"}):
            self.assertEqual(db.get_database_url(), "postgresql://from-env")

    def test_database_url_falls_back_to_streamlit_secrets(self):
        secrets = SimpleNamespace(get=lambda key: "postgresql://from-secrets")
        with patch.dict(os.environ), patch.object(db, "secrets", secrets):
            os.environ.pop("DATABASE_URL", None)
            self.assertEqual(db.get_database_url(), "postgresql://from-secrets")

    def test_missing_database_url_is_reported(self):
        def no_secrets(key):
            raise db.StreamlitSecretNotFoundError("no secrets file")
        with patch.dict(os.environ), patch.object(db, "secrets", SimpleNamespace(get=no_secrets)):
            os.environ.pop("DATABASE_URL", None)
            with self.assertRaises(db.DatabaseConfigurationError):
                db.get_database_url()

    def test_supabase_setup_creates_the_schema_and_tables(self):
        fake = FakePostgres()
        with patch.dict(os.environ, {"DATABASE_URL": "postgresql://example"}), \
                patch.object(db.PostgresConnection, "connect", return_value=fake) as connect:
            db.init_db()
        connect.assert_called_once_with("postgresql://example", sslmode="require", connect_timeout=10)
        self.assertIn("SET LOCAL search_path TO sustain, pg_catalog", fake.sql)
        self.assertIn("CREATE SCHEMA IF NOT EXISTS sustain", fake.sql)
        self.assertTrue(any("ALTER TABLE food_log ADD COLUMN quantity " in sql for sql in fake.sql))

    def test_queries_are_converted_to_postgres_placeholders(self):
        connection = db.PostgresConnection.__new__(db.PostgresConnection)  # no real connection
        with patch.object(psycopg.Connection, "execute", return_value="rows") as execute:
            self.assertEqual(connection.execute("SELECT ? + ?", (1, 2)), "rows")
        execute.assert_called_once_with("SELECT %s + %s", (1, 2))


class DatabaseGapTests(DatabaseTestCase):
    def test_unknown_username_cannot_log_in(self):
        self.assertIsNone(db.check_login("nobody", "secret1"))

    def test_weigh_in_without_a_profile_is_still_saved(self):
        db.save_weight_entry(self.user_id, "2026-11-20", 80.0)
        self.assertEqual(len(db.get_weight_entries(self.user_id)), 1)
        self.assertIsNone(db.get_profile(self.user_id))

    def test_logged_foods_are_listed_newest_first(self):
        db.add_food_entry(self.user_id, "2026-11-19", "Lunch", "Soup", 200, 8, 20, 6)
        db.add_food_entry(self.user_id, "2026-11-20", "Lunch", "Rice", 260, 5, 57, 1,
                          quantity=200, quantity_unit="g")
        db.update_food_quantity(self.user_id, "2026-11-20",
                                db.get_food_entries(self.user_id, "2026-11-20")[0]["id"], 100)
        scaled = db.get_logged_foods(self.user_id)
        self.assertEqual([food["food_name"] for food in scaled], ["Rice", "Soup"])
        self.assertEqual(scaled[0]["calories"], 130)  # 260 kcal per 200 g, now 100 g
        original = db.get_logged_foods(self.user_id, at_base_quantity=True)
        self.assertEqual(original[0]["calories"], 260)  # nutrition as first logged


class TargetsGapTests(DatabaseTestCase):
    def test_no_targets_before_the_questionnaire(self):
        self.assertIsNone(targets.recalibrate(self.user_id))


class FoodAutocompleteTests(DatabaseTestCase):
    def test_recent_foods_come_first_and_the_choice_is_returned(self):
        db.add_food_entry(self.user_id, "2026-11-20", "Breakfast", "Porridge", 350, 12, 55, 8)
        # the browser part is faked: it reports what was typed and which food was picked
        with patch.object(food_autocomplete, "_component") as component:
            component.return_value = SimpleNamespace(search="porr", select="recent-Porridge")
            query, selected = food_autocomplete.food_autocomplete(self.user_id)
            component.return_value = SimpleNamespace(search=None, select=None)
            _, nothing = food_autocomplete.food_autocomplete(self.user_id)
        self.assertEqual(query, "porr")
        self.assertEqual(selected["nutrients"]["calories"], 350)
        self.assertIsNone(nothing)
        names = [food["name"] for food in component.call_args.kwargs["data"]["foods"]]
        self.assertEqual(names[0], "Porridge")
        self.assertGreater(len(names), 1)  # the bundled USDA foods follow


class UsdaGapTests(unittest.TestCase):
    def test_query_must_be_text(self):
        with self.assertRaises(ValueError):
            usda.normalize_food_query(123)

    def test_badly_formed_nutrients_count_as_zero(self):
        food = usda.parse_food({"fdcId": 1, "description": "Mystery", "foodNutrients": "bad"})
        self.assertEqual(food["nutrients"]["calories"], 0.0)

    @patch("services.usda.urlopen", return_value=io.BytesIO(b'{"foods": []}'))
    def test_branded_foods_can_be_left_out(self, urlopen):
        usda.search_foods("rice", data_types=["Foundation", "SR Legacy"])
        self.assertIn("dataType=Foundation%2CSR+Legacy", urlopen.call_args.args[0].full_url)

    @patch("services.usda.urlopen", side_effect=HTTPError(usda.API_URL, 500, "Server Error", {}, None))
    def test_server_error_is_reported(self, urlopen):
        with self.assertRaises(usda.USDAError):
            usda.search_foods("banana")

    @patch("services.usda.urlopen", return_value=io.BytesIO(b"<html>not json</html>"))
    def test_invalid_response_is_reported(self, urlopen):
        with self.assertRaises(usda.USDAError):
            usda.search_foods("banana")


@patch.dict(os.environ, {"GROQ_API_KEY": "test-key"})
@patch("services.preference_parser.time.sleep")
@patch("services.preference_parser.urlopen")
class PreferenceParserGapTests(unittest.TestCase):
    def test_response_that_is_not_json_is_rejected(self, urlopen, sleep):
        urlopen.return_value = io.BytesIO(b"<html>Bad gateway</html>")
        with self.assertRaises(preference_parser.AIServiceError):
            preference_parser.request_filters("pasta")

    def test_answer_that_is_not_an_object_is_rejected(self, urlopen, sleep):
        body = {"choices": [{"message": {"content": "[1, 2]"}}]}
        urlopen.return_value = io.BytesIO(json.dumps(body).encode("utf-8"))
        with self.assertRaises(preference_parser.AIServiceError):
            preference_parser.request_filters("pasta")

    def test_busy_service_is_reported_after_every_retry(self, urlopen, sleep):
        # rate limited every time, with no Retry-After header
        urlopen.side_effect = HTTPError(preference_parser.API_URL, 429, "Too Many Requests", None, None)
        with self.assertRaisesRegex(preference_parser.AIServiceError, "busy"):
            preference_parser.request_filters("pasta")
        self.assertEqual(urlopen.call_count, preference_parser.MAX_ATTEMPTS)

    def test_missing_key_is_reported(self, urlopen, sleep):
        def no_secrets(key):
            raise preference_parser.StreamlitSecretNotFoundError("no secrets file")
        os.environ.pop("GROQ_API_KEY")  # the class's patch.dict puts it back afterwards
        with patch.object(preference_parser, "secrets", SimpleNamespace(get=no_secrets)):
            with self.assertRaisesRegex(preference_parser.AIServiceError, "not set"):
                preference_parser.request_filters("pasta")
        urlopen.assert_not_called()


class TdeeInputTests(unittest.TestCase):
    def test_bad_inputs_are_rejected(self):
        session = {"met": 5, "duration_minutes": 30, "sessions_per_week": 3}
        cases = {
            "weight is not a number": lambda: tdee.calculate_bmr(dict(BASE, weight_kg="heavy")),
            "weight is infinite": lambda: tdee.calculate_bmr(dict(BASE, weight_kg=float("inf"))),
            "body fat over 80%": lambda: tdee.calculate_bmr(dict(BASE, body_fat_pct=90)),
            "steps are not a number": lambda: tdee.normalize_step_count("lots"),
            "steps are True": lambda: tdee.normalize_step_count(True),
            "steps are a list": lambda: tdee.normalize_step_count([1]),
            "steps are negative": lambda: tdee.normalize_step_count(-5),
            "steps are a fraction": lambda: tdee.normalize_step_count(2.5),
            "sessions are text": lambda: tdee.calculate_eat(80, "running"),
            "a session is text": lambda: tdee.calculate_eat(80, ["running"]),
            "a session has no MET": lambda: tdee.calculate_eat(80, [{"duration_minutes": 30}]),
            "MET over 20": lambda: tdee.calculate_eat(80, [dict(session, met=25)]),
            "zero minutes": lambda: tdee.calculate_eat(80, [dict(session, duration_minutes=0)]),
            "over 21 sessions": lambda: tdee.calculate_eat(80, [dict(session, sessions_per_week=30)]),
            "negative workout steps": lambda: tdee.calculate_eat(80, [dict(session, steps_per_session=-1)]),
            "zero weight for exercise": lambda: tdee.calculate_eat(0, []),
            "unknown occupation": lambda: tdee.calculate_occupational_neat(80, "Astronaut", 8, 5),
            "zero weight for work": lambda: tdee.calculate_occupational_neat(0, "Desk Job", 8, 5),
            "over 16 work hours": lambda: tdee.calculate_occupational_neat(80, "Desk Job", 20, 5),
            "over 7 workdays": lambda: tdee.calculate_occupational_neat(80, "Desk Job", 8, 8),
            "negative work steps": lambda: tdee.calculate_occupational_neat(80, "Desk Job", 8, 5, -1),
            "negative exercise steps": lambda: tdee.calculate_neat(1700, 80, 6000, "Desk Job", -1),
            "unknown legacy occupation": lambda: tdee.calculate_neat(1700, 80, 6000, "Astronaut"),
            "negative macros for TEF": lambda: tdee.calculate_tef(-1, 0, 0),
            "body fat over 80% for protein": lambda: tdee._protein_reference_weight(dict(BASE, body_fat_pct=90)),
            "zero calories": lambda: tdee._estimate_macros(BASE, 0),
            "too few calories for protein and fat": lambda: tdee._estimate_macros(BASE, 500),
            "unknown occupation for TDEE": lambda: tdee.calculate_tdee(dict(BASE, occupation_type="Astronaut")),
            "macro missing": lambda: tdee.calculate_tdee(BASE, macros={"protein_g": 100}),
            "negative macro": lambda: tdee.calculate_tdee(BASE, macros={"protein_g": -1, "carbs_g": 0, "fat_g": 0}),
        }
        for name, bad_call in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                bad_call()

    def test_step_count_answers_are_understood(self):
        self.assertEqual(tdee.normalize_step_count("Unknown"), tdee.DEFAULT_UNKNOWN_STEPS)
        self.assertEqual(tdee.normalize_step_count("2,500 - 5,000"), 3750)  # range with spaces
        self.assertEqual(tdee.normalize_step_count("6,000"), 6000)
        self.assertEqual(tdee.calculate_eat(80, None), 0)


class TdeeWarningTests(unittest.TestCase):
    def warnings(self, **changes):
        return " ".join(tdee.calculate_tdee(dict(BASE, **changes))["warnings"])

    def test_unusual_profiles_get_a_warning(self):
        cardio = {"type": "Endurance training (medium intensity)", "met": 6.8,
                  "duration_minutes": 45, "sessions_per_week": 3}
        cases = {
            "Workdays per week were not provided": dict(occupation_hours_per_workday=8),
            "No active work hours were entered": dict(occupation_type="Heavy Labor",
                                                      occupation_hours_per_workday=0,
                                                      occupation_days_per_week=5),
            "activity_level is retained": dict(activity_level="Moderate"),
            "approximate step count": dict(daily_steps="2,500 - 5,000"),
            "Workout step counts were not provided": dict(exercise_sessions=[cardio]),
            "exceed total daily steps": dict(daily_steps=1000, exercise_sessions=[
                dict(cardio, steps_per_session=5000, sessions_per_week=7)]),
        }
        for message, changes in cases.items():
            with self.subTest(message):
                self.assertIn(message, self.warnings(**changes))


def raw_recipes():
    """A small dataset shaped like the Kaggle download, with one bad row of each kind."""
    rows = []
    for number in range(1, 101):
        rows.append({
            "Name": f"Recipe {number}", "RecipeCategory": "Test", "Keywords": ["Easy"],
            "RecipeIngredientParts": ["rice"], "RecipeIngredientQuantities": ["1"],
            "RecipeInstructions": ["Cook."], "RecipeServings": 4.0, "RecipeYield": None,
            "AggregatedRating": None, "ReviewCount": None,
            **{column: float(number) for column in food_data.NUTRITION_COLUMNS},
        })
    rows[0]["Name"] = None                    # missing value
    rows[1]["RecipeIngredientParts"] = []     # no ingredients
    rows[2]["Calories"] = 0.0                 # zero calories
    rows[3]["SugarContent"] = 500.0           # more sugar than carbs
    rows[50]["Calories"] = 100_000.0          # extreme outlier
    return pd.DataFrame(rows)


class RecipeDataCleaningTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_bad_recipes_are_removed(self):
        clean = food_data.remove_incorrect(food_data.remove_nulls(raw_recipes()))
        self.assertNotIn("Recipe 1", set(clean["Name"]))   # had a missing value
        for name in ("Recipe 2", "Recipe 3", "Recipe 4"):  # no ingredients, 0 kcal, too much sugar
            self.assertNotIn(name, set(clean["Name"]))
        self.assertNotIn("RecipeYield", clean.columns)
        self.assertNotIn("Recipe 51", set(food_data.remove_outliers(clean)["Name"]))

    def test_scaling_puts_nutrition_between_0_and_1(self):
        recipes = food_data.remove_nulls(raw_recipes())
        scaled = food_data.scale_nutrition(recipes)
        for column in food_data.NUTRITION_COLUMNS:
            self.assertAlmostEqual(scaled[column].min(), 0.0)
            self.assertAlmostEqual(scaled[column].max(), 1.0)
        self.assertEqual(recipes["Calories"].max(), 100_000.0)  # the original is unchanged

    def test_local_copy_is_used_before_downloading(self):
        raw_recipes().to_parquet(self.folder / "recipes.parquet", index=False)
        with patch.object(food_data, "OUTPUT_FOLDER", self.folder), \
                patch.object(food_data.kagglehub, "dataset_download") as download:
            self.assertEqual(len(food_data.load_recipes()), 100)
        download.assert_not_called()

    def test_dataset_is_downloaded_when_there_is_no_local_copy(self):
        downloaded = self.folder / "downloaded.parquet"
        raw_recipes().to_parquet(downloaded, index=False)
        with patch.object(food_data, "OUTPUT_FOLDER", self.folder / "empty"), \
                patch.object(food_data.kagglehub, "dataset_download", return_value=str(downloaded)):
            self.assertEqual(len(food_data.load_recipes()), 100)

    def test_cleaning_script_saves_both_files_and_the_database_is_built_from_them(self):
        with patch.object(food_data, "load_recipes", return_value=raw_recipes()), \
                patch.object(food_data, "OUTPUT_FOLDER", self.folder), \
                redirect_stdout(io.StringIO()):
            food_data.main()
        self.assertTrue((self.folder / "recipes_clean.parquet").exists())
        self.assertTrue((self.folder / "recipes_scaled.parquet").exists())

        with patch.object(recipe_search, "OUTPUT_FOLDER", self.folder), \
                patch.object(recipe_search, "save_database") as save_database:
            recipes = recipe_search.build_database()
        save_database.assert_called_once()
        self.assertIn("ScaledCalories", recipes.columns)
        self.assertIn("Vegan", recipes.columns)


if __name__ == "__main__":
    unittest.main()