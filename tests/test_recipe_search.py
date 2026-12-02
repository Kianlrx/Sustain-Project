import gzip
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from services.recipe_search import (
    RecipeDatabaseUnavailable, add_tags, ensure_database, find_recipes, get_recipe, save_database,
)


def make_recipe(recipe_id, name, parts, calories, carbs, steps=3, keywords=(), cholesterol=0.0):
    return {
        "RecipeId": recipe_id,
        "Name": name,
        "RecipeCategory": "Test",
        "Keywords": list(keywords),
        "Images": [],
        "RecipeIngredientParts": parts,
        "RecipeIngredientQuantities": ["1"] * len(parts),
        "RecipeInstructions": ["Mix it."] * steps,
        "DatePublished": pd.Timestamp("2020-01-01", tz="UTC"),
        "Calories": calories,
        "ProteinContent": 20.0,
        "CarbohydrateContent": carbs,
        "FatContent": 10.0,
        "FiberContent": 0.0,
        "CholesterolContent": cholesterol,
    }


RECIPES = pd.DataFrame([
    make_recipe(1, "Pork Sate", ["soy sauce", "lime"], 500, 20),
    make_recipe(2, "Tofu Salad", ["tofu", "lettuce"], 300, 8, keywords=["Lunch", "< 15 Mins"]),
    make_recipe(3, "Cheese Omelette", ["eggs", "cheese"], 400, 2, cholesterol=300.0),
    make_recipe(4, "Nutmeg Rice", ["rice", "nutmeg"], 350, 60, steps=12),
])

EXTRA_RECIPES = pd.DataFrame([
    make_recipe(5, "Almond Milk Smoothie", ["almond milk", "banana"], 200, 30),
    make_recipe(6, "Pot Roast", ["sirloin tip roast"], 600, 5, cholesterol=150.0),
    make_recipe(7, "Easy Crock Pot Dinner", ["oregano", "diced tomatoes"], 450, 10, cholesterol=90.0),
])


class TestTags(unittest.TestCase):
    def setUp(self):
        self.tagged = add_tags(RECIPES).set_index("RecipeId")

    def test_pork_found_in_name_when_missing_from_ingredients(self):
        self.assertEqual(self.tagged.loc[1, "PorkFree"], 0)

    def test_soy_sauce_counts_as_soy_and_gluten(self):
        self.assertEqual(self.tagged.loc[1, "SoyFree"], 0)
        self.assertEqual(self.tagged.loc[1, "GlutenFree"], 0)

    def test_nutmeg_is_not_a_tree_nut(self):
        self.assertEqual(self.tagged.loc[4, "TreeNutsFree"], 1)

    def test_diet_tags(self):
        self.assertEqual(self.tagged.loc[2, "Vegan"], 1)
        self.assertEqual(self.tagged.loc[3, "Vegetarian"], 1)
        self.assertEqual(self.tagged.loc[3, "Vegan"], 0)
        self.assertEqual(self.tagged.loc[1, "Vegetarian"], 0)

    def test_plant_milk_is_a_nut_not_dairy(self):
        tagged = add_tags(EXTRA_RECIPES).set_index("RecipeId")
        self.assertEqual(tagged.loc[5, "DairyFree"], 1)
        self.assertEqual(tagged.loc[5, "TreeNutsFree"], 0)
        self.assertEqual(tagged.loc[5, "Vegan"], 1)

    def test_meat_cuts_are_not_vegetarian(self):
        tagged = add_tags(EXTRA_RECIPES).set_index("RecipeId")
        self.assertEqual(tagged.loc[6, "Vegetarian"], 0)

    def test_cholesterol_means_not_vegan(self):
        tagged = add_tags(EXTRA_RECIPES).set_index("RecipeId")
        self.assertEqual(tagged.loc[7, "Vegan"], 0)

    def test_keto_uses_net_carbs(self):
        self.assertEqual(self.tagged.loc[3, "Keto"], 1)
        self.assertEqual(self.tagged.loc[4, "Keto"], 0)

    def test_skill_level(self):
        self.assertEqual(self.tagged.loc[2, "SkillLevel"], 1)
        self.assertEqual(self.tagged.loc[4, "SkillLevel"], 3)


class TestCatalogDownload(unittest.TestCase):
    @patch.dict(os.environ, {"RECIPE_DATABASE_URL": "https://example.com/recipes.db.gz"})
    @patch("services.recipe_search.urlopen")
    def test_first_search_can_cache_and_reuse_a_compressed_catalog(self, download):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.db"
            path = Path(folder) / "cache" / "recipes.db"
            save_database(add_tags(RECIPES), source)
            download.return_value = io.BytesIO(gzip.compress(source.read_bytes()))
            self.assertEqual(ensure_database(path), path)
            self.assertEqual(ensure_database(path), path)
            self.assertEqual(get_recipe(2, db_path=path)["Name"], "Tofu Salad")
            download.assert_called_once()

    @patch.dict(os.environ, {"RECIPE_DATABASE_URL": "https://example.com/recipes.db"})
    @patch("services.recipe_search.urlopen", return_value=io.BytesIO(b"not a database"))
    def test_invalid_download_leaves_no_cache(self, download):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "recipes.db"
            with self.assertRaises(RecipeDatabaseUnavailable):
                ensure_database(path)
            self.assertEqual(list(path.parent.iterdir()), [])


class TestFindRecipes(unittest.TestCase):
    def setUp(self):
        folder = tempfile.mkdtemp()
        self.db_path = os.path.join(folder, "test.db")
        save_database(add_tags(RECIPES), self.db_path)

    def find_ids(self, **filters):
        return list(find_recipes(db_path=self.db_path, **filters)["RecipeId"])

    def test_calorie_budget_and_order(self):
        self.assertEqual(self.find_ids(calories=(None, 400)), [3, 4, 2])

    def test_macro_range(self):
        self.assertEqual(self.find_ids(calories=(320, 450)), [3, 4])
        self.assertEqual(self.find_ids(carbs=(5, 30)), [1, 2])

    def test_keyword_filter(self):
        self.assertEqual(self.find_ids(keywords=["Lunch"]), [2])
        self.assertEqual(self.find_ids(keywords=["Lunch", "Dinner"]), [])

    def test_get_recipe(self):
        recipe = get_recipe(3, db_path=self.db_path)
        self.assertEqual(recipe["Name"], "Cheese Omelette")
        self.assertEqual(recipe["RecipeIngredientParts"], ["eggs", "cheese"])
        self.assertIsNone(get_recipe(999, db_path=self.db_path))

    def test_diet_filter(self):
        self.assertEqual(self.find_ids(diets=["Vegan"]), [4, 2])

    def test_allergen_filter(self):
        self.assertEqual(self.find_ids(allergens=["Eggs", "Soy"]), [4])

    def test_typed_in_allergen(self):
        self.assertEqual(self.find_ids(allergens=["lettuce"]), [1, 3, 4])

    def test_skill_filter(self):
        self.assertEqual(self.find_ids(skill="Beginner"), [1, 3, 2])

    def test_unknown_diet(self):
        with self.assertRaises(ValueError):
            self.find_ids(diets=["Paleo"])


if __name__ == "__main__":
    unittest.main()
