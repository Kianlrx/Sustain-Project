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
    "Lentils, raw": [usda_food(1, "Butter, salted", 717), usda_food(2, "Lentils, raw", 350, 25, 60, 1)],
    "Oil, olive": [usda_food(3, "Oil, olive, salad or cooking", 884, fat=100)],
    "Salt, table": [usda_food(4, "Salt, table", 0)],
    "Spices, garam masala": [],
}


def fake_search(name, page_size=25, timeout=10, data_types=None):
    return CATALOG.get(name, [])


def recipe(grams=(150, 10), names=("Lentils, raw", "Oil, olive")):
    return {
        "Name": "Lentil Bowl", "RecipeIngredientParts": [name.split(",")[0].lower() for name in names],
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
        # 120 g lentils + 10 g oil is 508 kcal, so 118% of it fits the 600 kcal budget
        checked = recipe_verifier.verify_recipe(recipe(grams=(120, 10)), BUDGET)
        self.assertEqual(checked["Verification"]["status"], "adjusted")
        self.assertEqual(checked["Verification"]["portion"], 1.18)
        self.assertEqual(round(checked["Calories"]), 600)
        self.assertTrue(checked["Verified"])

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

    def test_energy_is_worked_out_when_usda_has_none(self, search, ask):
        food = usda_food(9, "Oil, olive", 0, fat=100, energy_id=9999)
        self.assertEqual(recipe_verifier._per_100g(food)["calories"], 900)

    def test_usda_outage_means_unverified(self, search, ask):
        search.side_effect = usda.USDAError("down")
        checked = recipe_verifier.verify_recipe(recipe(), BUDGET)
        self.assertEqual(checked["Verification"]["status"], "unverified")
        self.assertIn("could not be reached", checked["Verification"]["reason"])
        self.assertEqual(checked["Calories"], 610.0)


if __name__ == "__main__":
    unittest.main()
