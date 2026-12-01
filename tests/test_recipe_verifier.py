import unittest
from unittest.mock import patch

from services import recipe_verifier, usda
from services.preference_parser import AIServiceError

BUDGET = {"calories": 600, "protein_g": 45, "carbs_g": 60, "fat_g": 18}


def usda_food(fdc_id, description, calories, protein=0.0, carbs=0.0, fat=0.0, energy_id=1008):
    # one USDA search result, with nutrients per 100 g
    values = [(energy_id, calories), (1003, protein), (1005, carbs), (1004, fat)]
    return {"fdcId": fdc_id, "description": description,
            "foodNutrients": [{"nutrientId": nid, "value": value} for nid, value in values]}


# what the fake USDA search returns for each ingredient name
CATALOG = {
    "Lentils, raw": [
        usda_food(1, "Butter, salted", 717), usda_food(2, "Lentils, raw", 350, 25, 60, 1),
        usda_food(5, "Lentils, green, raw", 350, 25, 60, 1),
    ],
    "Oil, olive": [usda_food(3, "Oil, olive, salad or cooking", 884, fat=100)],
    "Salt, table": [usda_food(4, "Salt, table", 0)],
    "Spices, garam masala": [],
}


def fake_search(name, page_size=25, timeout=10, data_types=None):
    return CATALOG.get(name, [])


def recipe(grams=(150, 10), names=("Lentils, raw", "Oil, olive")):
    return {
        "Name": "Lentil Bowl", "RecipeIngredientParts": [name.split(",")[0].lower() for name in names],
        "RecipeIngredientQuantities": [f"{weight:g} g" for weight in grams],
        "IngredientGrams": list(grams), "IngredientUSDANames": list(names),
        "Calories": 610.0, "ProteinContent": 40.0, "CarbohydrateContent": 90.0, "FatContent": 12.0,
    }


# without the AI, matching falls back to the closest words
@patch("services.recipe_verifier.preference_parser.ask_model", side_effect=AIServiceError("no AI in tests"))
@patch("services.recipe_verifier.usda.search_raw_foods", side_effect=fake_search)
class VerifyTests(unittest.TestCase):
    def setUp(self):
        recipe_verifier.find_options.cache_clear()

    def test_matches_need_most_of_the_words(self, search, ask):
        self.assertEqual(recipe_verifier.match_score("Onions, raw", "Onions, raw"), 1)
        # "salt" is not "salted", so salted butter is not a match for salt
        self.assertEqual(recipe_verifier.match_score("Salt, table", "Butter, salted"), 0)
        # how it's cut doesn't matter, but the food itself does
        self.assertEqual(recipe_verifier.match_score("Garlic, minced", "Garlic, raw"), 1)
        self.assertEqual(recipe_verifier.match_score("ground cumin", "Flaxseed, ground"), 0)

    def test_closest_option_comes_first(self, search, ask):
        options = recipe_verifier.find_options("Lentils, raw")
        self.assertEqual(options[0]["description"], "Lentils, raw")
        self.assertNotIn("Butter, salted", [option["description"] for option in options])
        self.assertEqual(recipe_verifier.find_options("Spices, garam masala"), ())
        # the core USDA data is tried first, then every food type
        self.assertEqual(search.call_args_list[-1].kwargs.get("data_types"), None)

    def test_bundled_everyday_foods_are_offered(self, search, ask):
        # USDA's search ranks plain milk badly, so the app's own list of common foods is offered first
        self.assertEqual(recipe_verifier.find_options("milk whole")[0]["description"], "Whole milk (3.25% fat)")

    def test_ai_picks_between_the_options(self, search, ask):
        ask.side_effect = None
        ask.return_value = {"choices": [{"ingredient": 1, "option": 2}, {"ingredient": 2, "option": 0}]}
        options = [recipe_verifier.find_options("Lentils, raw"), recipe_verifier.find_options("Oil, olive")]
        picks = recipe_verifier.pick_matches(["Lentils, raw", "Oil, olive"], options)
        self.assertEqual(picks[0], options[0][1])
        self.assertIsNone(picks[1])  # the AI said none of the options is the same food
        self.assertIn("1) Lentils, raw", ask.call_args.args[1])

    def test_bad_ai_answers_are_ignored(self, search, ask):
        ask.side_effect = None
        ask.return_value = {"choices": [{"ingredient": 7, "option": 1}, {"ingredient": 1, "option": 99}]}
        options = [recipe_verifier.find_options("Lentils, raw")]
        # nothing usable came back, so the closest word match is kept
        self.assertEqual(recipe_verifier.pick_matches(["Lentils, raw"], options)[0]["description"], "Lentils, raw")

    def test_verified_when_usda_calories_fit(self, search, ask):
        # 150 g lentils is 525 kcal and 10 g oil is 88 kcal, 613 in total
        checked = recipe_verifier.verify_recipe(recipe(), BUDGET)
        self.assertEqual(checked["Verification"]["status"], "verified")
        self.assertTrue(checked["Verified"])
        self.assertEqual(checked["Calories"], 613.4)
        self.assertEqual(checked["ProteinContent"], 37.5)
        self.assertEqual(checked["Verification"]["ai_estimate"]["calories"], 610.0)
        self.assertEqual(checked["Verification"]["ingredients"][0]["usda_food"], "Lentils, raw")

    def test_portion_is_adjusted_when_a_bit_off(self, search, ask):
        # Scale the lentils while leaving the 10 g oil fixed.
        checked = recipe_verifier.verify_recipe(recipe(grams=(120, 10)), BUDGET)
        self.assertEqual(checked["Verification"]["status"], "adjusted")
        self.assertEqual(checked["Verification"]["portion"], 1.0)
        self.assertEqual(checked["IngredientGrams"], [146, 10])
        self.assertEqual(checked["RecipeIngredientQuantities"], ["146 g", "10 g"])
        self.assertEqual(checked["Calories"], 599.4)
        self.assertTrue(checked["Verified"])

    def test_rounds_main_ingredients_and_keeps_seasoning_precision(self, search, ask):
        item = recipe(
            grams=(150.5, 4.5, 0.5, 1.5), names=("Lentils, raw", "Olive oil", "Chilli powder", "Sea salt"),
        )
        checked = recipe_verifier.verify_recipe(item, {"calories": 570})
        self.assertEqual(checked["RecipeIngredientQuantities"], ["151 g", "4.5 g", "0.5 g", "1.5 g"])
        self.assertEqual(checked["Calories"], 569.7)
        self.assertEqual([row["grams"] for row in checked["Verification"]["ingredients"]], [151, 4.5, 0.5, 1.5])
        entries, missing = recipe_verifier.diary_ingredients(checked)
        self.assertEqual(missing, [])
        self.assertEqual([entry["quantity"] for entry in entries], [151, 4.5, 0.5, 1.5])

    def test_flagged_when_far_off(self, search, ask):
        checked = recipe_verifier.verify_recipe(recipe(grams=(300, 30)), BUDGET)
        self.assertEqual(checked["Verification"]["status"], "flagged")
        self.assertFalse(checked["Verified"])
        self.assertGreater(checked["Calories"], 1000)

    def test_unmatched_ingredient_means_unverified(self, search, ask):
        checked = recipe_verifier.verify_recipe(recipe(grams=(150, 2), names=("Lentils, raw", "Spices, garam masala")), BUDGET)
        self.assertEqual(checked["Verification"]["status"], "unverified")
        self.assertIn("spices", checked["Verification"]["reason"])
        # the AI's numbers stay because USDA could not check everything
        self.assertEqual(checked["Calories"], 610.0)
        self.assertFalse(checked["Verified"])

    def test_water_and_salt_add_nothing(self, search, ask):
        checked = recipe_verifier.verify_recipe(
            recipe(grams=(170, 250, 2), names=("Lentils, raw", "Water", "Salt, table")), BUDGET)
        self.assertEqual(checked["Verification"]["status"], "verified")
        self.assertEqual(checked["Calories"], 595.0)

    def test_plain_water_ice_and_salt_bypass_search_even_with_bad_usda_hints(self, search, ask):
        item = recipe(grams=(600, 40, 2.5), names=("Water plain", "Frozen dessert", "Salted crackers"))
        item["RecipeIngredientParts"] = ["water", "ice cubes", "fine sea salt"]
        search.side_effect = AssertionError("Plain ingredients must not call USDA")
        checked = recipe_verifier.verify_recipe(item, BUDGET)
        rows = checked["Verification"]["ingredients"]
        self.assertEqual(checked["Calories"], 0.0)
        self.assertEqual([row["calories"] for row in rows], [0.0, 0.0, 0.0])
        self.assertEqual(rows[0]["usda_food"], "Plain water (built-in)")
        search.assert_not_called()
        ask.assert_not_called()

    def test_coconut_water_uses_its_own_nutrition_even_with_a_plain_water_hint(self, search, ask):
        item = recipe(grams=(100,), names=("Water plain",))
        item["RecipeIngredientParts"] = ["coconut water"]
        search.side_effect = None
        search.return_value = [
            usda_food(12, "Water, bottled, plain", 0),
            usda_food(13, "Coconut water", 19, carbs=3.7),
        ]
        checked = recipe_verifier.verify_recipe(item, {"calories": 19})
        self.assertEqual(checked["Calories"], 19.0)
        self.assertEqual(search.call_args.args[0], "coconut water")
        ask.assert_not_called()

    def test_plain_chilli_powder_uses_generic_usda_record_without_search(self, search, ask):
        item = recipe(grams=(0.5,), names=("Chilli powder",))
        checked = recipe_verifier.verify_recipe(item, {"calories": 1.41})
        row, = checked["Verification"]["ingredients"]
        self.assertEqual(row["usda_food"], "Spices, chili powder")
        self.assertAlmostEqual(row["calories"], 1.41)
        search.assert_not_called()
        ask.assert_not_called()

    def test_impossible_spice_nutrition_cannot_be_logged_from_an_older_recipe(self, search, ask):
        item = recipe(grams=(0.5,), names=("Chilli powder",))
        item["Verification"] = {"ingredients": [{
            "usda_food": "CHILLI POWDER",
            "nutrients": {"calories": 37.5, "protein_g": 0, "carbs_g": 0, "fat_g": 0},
        }]}
        self.assertEqual(recipe_verifier.diary_ingredients(item), ([], ["chilli powder"]))

    def test_diary_ignores_stale_cracker_nutrition_for_plain_water(self, search, ask):
        item = recipe(grams=(600,), names=("Water plain",))
        item["RecipeIngredientParts"] = ["water"]
        item["Verification"] = {"ingredients": [{
            "usda_food": "Crackers, matzo, plain",
            "nutrients": {"calories": 2370, "protein_g": 60, "carbs_g": 520, "fat_g": 10},
        }]}
        entries, missing = recipe_verifier.diary_ingredients(item)
        self.assertEqual(missing, [])
        self.assertEqual(entries, [{
            "food_name": "water", "quantity": 600, "quantity_unit": "g",
            "calories": 0, "protein_g": 0, "carbs_g": 0, "fat_g": 0,
        }])

    def test_energy_is_worked_out_when_usda_has_none(self, search, ask):
        food = usda_food(9, "Oil, olive", 0, fat=100, energy_id=9999)
        self.assertEqual(recipe_verifier._per_100g(food)["calories"], 900)

    def test_salt_and_olive_oil_log_with_their_own_nutrition(self, search, ask):
        checked = recipe_verifier.verify_recipe(
            recipe(grams=(6.8, 18.36), names=("Sea salt", "Olive oil")), {"calories": 162}
        )
        entries, missing = recipe_verifier.diary_ingredients(checked)
        self.assertEqual(missing, [])
        self.assertEqual([(entry["calories"], entry["fat_g"]) for entry in entries], [(0, 0), (162, 18)])
        search.assert_not_called()

    def test_missing_ingredient_nutrition_prevents_inaccurate_diary_entries(self, search, ask):
        checked = recipe_verifier.verify_recipe(
            recipe(grams=(150, 2), names=("Lentils, raw", "Spices, garam masala")), BUDGET
        )
        entries, missing = recipe_verifier.diary_ingredients(checked)
        self.assertEqual(entries, [])
        self.assertTrue(missing)

    def test_pasta_lookup_rejects_the_wrong_preparation(self, search, ask):
        search.side_effect = None
        search.return_value = [
            usda_food(10, "Pasta, cooked", 158),
            usda_food(11, "Pasta, dry", 371),
        ]
        for name, expected in (("Pasta, dry", 371), ("Pasta, cooked", 158)):
            with self.subTest(name=name):
                checked = recipe_verifier.verify_recipe(recipe(grams=(100,), names=(name,)), {"calories": expected})
                self.assertEqual(checked["Verification"]["ingredients"][0]["calories"], expected)
        search.return_value = [usda_food(10, "Pasta, cooked", 158)]
        recipe_verifier.find_options.cache_clear()
        self.assertEqual(recipe_verifier.find_options("Pasta, dry"), ())

    def test_conflicting_preparation_is_left_unverified(self, search, ask):
        item = recipe(grams=(100,), names=("Pasta, dry",))
        item["RecipeIngredientParts"] = ["cooked pasta"]
        checked = recipe_verifier.verify_recipe(item, BUDGET)
        row = checked["Verification"]["ingredients"][0]
        self.assertEqual(row["usda_food"], "Conflicting preparation")
        self.assertIsNone(row["calories"])
        search.assert_not_called()

    def test_olive_oil_uses_the_displayed_weight(self, search, ask):
        checked = recipe_verifier.verify_recipe(
            recipe(grams=(4.5, 4), names=("Olive oil", "Extra virgin olive oil")), {"calories": 75}
        )
        rows = checked["Verification"]["ingredients"]
        self.assertEqual([row["grams"] for row in rows], [4.5, 4])
        self.assertAlmostEqual(rows[0]["calories"], 39.78)
        self.assertAlmostEqual(rows[1]["calories"], 35.36)
        search.assert_not_called()

    def test_duplicate_oil_is_combined_before_diary_logging(self, search, ask):
        checked = recipe_verifier.verify_recipe(
            recipe(grams=(4.5, 13.5), names=("Olive oil", "Olive oil")), {"calories": 159}
        )
        self.assertEqual(checked["RecipeIngredientQuantities"], ["18 g"])
        entries, missing = recipe_verifier.diary_ingredients(checked)
        self.assertEqual(missing, [])
        self.assertEqual([(entry["quantity"], entry["calories"]) for entry in entries], [(18, 159)])

    def test_same_display_name_keeps_different_preparations_separate(self, search, ask):
        item = recipe(grams=(40, 100), names=("Pasta, dry", "Pasta, cooked"))
        checked = recipe_verifier.verify_recipe(item, BUDGET)
        self.assertEqual(checked["RecipeIngredientParts"], ["pasta", "pasta"])
        self.assertEqual(checked["RecipeIngredientQuantities"], ["40 g", "100 g"])

    def test_usda_outage_means_unverified(self, search, ask):
        search.side_effect = usda.USDAError("down")
        checked = recipe_verifier.verify_recipe(recipe(), BUDGET)
        self.assertEqual(checked["Verification"]["status"], "unverified")
        self.assertIn("could not be reached", checked["Verification"]["reason"])
        self.assertEqual(checked["Calories"], 610.0)


if __name__ == "__main__":
    unittest.main()
