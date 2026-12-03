import json
import os
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from services import recipe_finder, recipe_generator
from services.preference_parser import API_URL, AIServiceError, default_filters

BUDGET = {"calories": 600, "protein_g": 45, "carbs_g": 60, "fat_g": 18}


def model_recipe(**changes):
    # what the model sends back for a recipe, before it is turned into the dataset format
    recipe = {
        "name": "Chickpea Curry",
        "cook_minutes": 25,
        "ingredients": [{"quantity": "200 g", "name": "chickpeas", "grams": 50, "usda_name": "chickpeas"}, {"quantity": "1 tbsp", "name": "olive oil", "grams": 50, "usda_name": "olive oil"}],
        "instructions": ["Fry the spices.", "Add the chickpeas and simmer."],
        "calories": 610, "protein_g": 40, "carbs_g": 62, "fat_g": 17, "fiber_g": 12,
    }
    recipe.update(changes)
    return recipe


def vegan_query(**profile):
    filters = default_filters("Dinner")
    filters.update(diets=["Vegan"], exclusions=["mushroom"], max_cook_minutes=30, high_protein=True)
    return recipe_finder.build_query(filters, BUDGET, {"allergens": ["Peanuts"], "cooking_skill": "Beginner", **profile})


def groq_answer(content):
    # what Groq sends back: the model's JSON answer as a string inside the first choice
    response = MagicMock()
    response.read.return_value = json.dumps({"choices": [{"message": {"content": json.dumps(content)}}]}).encode()
    response.__enter__.return_value = response
    return response


class PromptTests(unittest.TestCase):
    def test_prompt_has_every_constraint(self):
        prompt = recipe_generator.build_prompt("something with chickpeas", "Dinner", BUDGET, vegan_query())
        for text in ["Dinner", "something with chickpeas", "600 kcal", "45 g protein", "60 g carbs", "18 g fat",
                     "high protein", "31 minutes", "Beginner", "Vegan", "Peanuts", "mushroom"]:
            self.assertIn(text, prompt)

    def test_prompt_without_craving_or_limits(self):
        query = recipe_finder.build_query(default_filters("Snack"), {"calories": 200})
        prompt = recipe_generator.build_prompt("", "Snack", {"calories": 200}, query)
        self.assertIn("Meal: Snacks", prompt)
        self.assertIn("What they feel like: anything", prompt)
        self.assertIn("Never use: nothing", prompt)

    def test_schema_is_strict(self):
        # Groq's strict mode needs every field required and no extra fields
        schema = recipe_generator.RECIPE_SCHEMA
        self.assertEqual(set(schema["required"]), set(schema["properties"]))
        self.assertFalse(schema["additionalProperties"])
        item = schema["properties"]["ingredients"]["items"]
        self.assertEqual(set(item["required"]), set(item["properties"]))


class RecipeFormatTests(unittest.TestCase):
    def test_answer_becomes_a_dataset_recipe(self):
        recipe = recipe_generator.to_recipe(model_recipe(), "Dinner")
        self.assertTrue(recipe["RecipeId"].startswith("ai-"))
        self.assertEqual(recipe["Name"], "Chickpea Curry")
        self.assertEqual(recipe["CookTime"], "PT25M")
        self.assertEqual(recipe["RecipeIngredientParts"], ["chickpeas", "olive oil"])
        self.assertEqual(recipe["RecipeIngredientQuantities"], ["200 g", "1 tbsp"])
        self.assertEqual(recipe["IngredientGrams"], [50, 50])
        self.assertEqual(recipe["IngredientUSDANames"], ["chickpeas", "olive oil"])
        self.assertEqual(recipe["RecipeInstructions"], ["Fry the spices.", "Add the chickpeas and simmer."])
        self.assertEqual(recipe["Calories"], 610)
        self.assertEqual(recipe["ProteinContent"], 40)
        self.assertFalse(recipe["Verified"])

    def test_incomplete_answers_are_rejected(self):
        for broken in [model_recipe(name=" "), model_recipe(ingredients=[]), model_recipe(instructions=[" "]), model_recipe(instructions=["Cook everything."]),
                       model_recipe(cook_minutes=0), model_recipe(calories=0), model_recipe(fat_g=-1),
                       model_recipe(ingredients=[{"quantity": "1", "name": "egg", "grams": -5, "usda_name": "Egg"}])]:
            with self.assertRaises(AIServiceError):
                recipe_generator.to_recipe(broken, "Dinner")
        with self.assertRaises(AIServiceError):
            recipe_generator.to_recipe({"name": "No parts"}, "Dinner")

    def test_limit_counts_pantry_ingredients(self):
        ingredient = {"quantity": "1 g", "name": "table salt", "grams": 1, "usda_name": "salt"}
        ingredients = [ingredient] * recipe_generator.MAX_INGREDIENTS
        recipe = recipe_generator.to_recipe(model_recipe(ingredients=ingredients), "Dinner")
        self.assertEqual(len(recipe["IngredientGrams"]), recipe_generator.MAX_INGREDIENTS)
        with self.assertRaisesRegex(AIServiceError, "at most 10 ingredients"):
            recipe_generator.to_recipe(model_recipe(ingredients=[*ingredients, ingredient]), "Dinner")


class RuleTests(unittest.TestCase):
    def check(self, **changes):
        return recipe_generator.rule_breaks(recipe_generator.to_recipe(model_recipe(**changes), "Dinner"), vegan_query())

    def test_safe_recipe_breaks_nothing(self):
        self.assertEqual(self.check(), [])

    def test_butter_is_not_vegan(self):
        self.assertIn("Vegan", self.check(ingredients=[{"quantity": "1 tbsp", "name": "butter", "grams": 50, "usda_name": "butter"}]))

    def test_plant_milk_is_vegan(self):
        self.assertEqual(self.check(ingredients=[{"quantity": "200 ml", "name": "oat milk", "grams": 50, "usda_name": "oat milk"}]), [])

    def test_allergens_and_typed_words_are_caught(self):
        broken = self.check(ingredients=[{"quantity": "20 g", "name": "peanuts", "grams": 50, "usda_name": "peanuts"}, {"quantity": "50 g", "name": "mushrooms", "grams": 50, "usda_name": "mushrooms"}])
        self.assertIn("Peanuts", broken)
        self.assertIn("mushroom", broken)

    @patch("services.preference_parser.ask_model")
    def test_final_steps_retry_when_ingredients_are_missing_or_amounts_are_rewritten(self, ask):
        recipe = recipe_generator.to_recipe(model_recipe(), "Dinner")
        query = recipe_finder.build_query(default_filters("Dinner"), BUDGET)
        corrected = {
            "steps": [
                {"direction": "Heat the olive oil.", "ingredient_ids": [2]},
                {"direction": "Add the chickpeas to the hot oil and simmer.", "ingredient_ids": [1]},
            ],
        }
        first, second = corrected["steps"]
        incomplete = {"steps": [first, {"direction": "Simmer gently.", "ingredient_ids": []}]}
        wrong_amount = {"steps": [dict(first, direction="Heat 30 g of olive oil."), second]}
        ask.side_effect = [incomplete, wrong_amount, corrected]
        final = recipe_generator.write_final_steps(recipe, query)
        self.assertEqual(final["RecipeInstructions"], [
            "Heat the olive oil (1 tbsp olive oil).", "Add the chickpeas to the hot oil and simmer (200 g chickpeas).",
        ])
        self.assertIn("chickpeas", json.loads(ask.call_args_list[1].args[1])["revise"])
        self.assertIn("from step 1", json.loads(ask.call_args_list[2].args[1])["revise"])

    @patch("services.preference_parser.ask_model")
    def test_complete_draft_directions_take_final_amounts_without_another_model_call(self, ask):
        recipe = recipe_generator.to_recipe(model_recipe(instructions=[
            "Heat the olive oil.", "Add the chickpeas and simmer for 10 minutes.",
        ]), "Dinner")
        query = recipe_finder.build_query(default_filters("Dinner"), BUDGET)
        recipe["RecipeIngredientQuantities"] = ["50 g", "50 g"]
        final = recipe_generator.write_final_steps(recipe, query, reuse_draft=True)
        self.assertEqual(final["RecipeInstructions"], [
            "Heat the olive oil (50 g olive oil).", "Add the chickpeas and simmer for 10 minutes (50 g chickpeas).",
        ])
        ask.assert_not_called()

    @patch("services.preference_parser.ask_model")
    def test_final_steps_recovers_omitted_ids_when_the_directions_use_the_ingredients(self, ask):
        recipe = recipe_generator.to_recipe(model_recipe(ingredients=[
            {"quantity": "60 g", "name": "onion, raw", "grams": 60, "usda_name": "onion raw"},
            {"quantity": "120 g", "name": "white rice, cooked", "grams": 120, "usda_name": "white rice cooked"},
        ]), "Lunch")
        query = recipe_finder.build_query(default_filters("Lunch"), BUDGET)
        ask.return_value = {"steps": [
            {"direction": "Finely dice the onion and sauté until soft.", "ingredient_ids": []},
            {"direction": "Stir in the rice and heat through.", "ingredient_ids": []},
        ]}
        final = recipe_generator.write_final_steps(recipe, query)
        self.assertIn("60 g onion", final["RecipeInstructions"][0])
        self.assertIn("120 g white rice", final["RecipeInstructions"][1])
        ask.assert_called_once()

    @patch("services.preference_parser.ask_model")
    def test_final_steps_retry_model_schema_rejection_and_repeated_measurement(self, ask):
        recipe = recipe_generator.to_recipe(model_recipe(), "Dinner")
        query = recipe_finder.build_query(default_filters("Dinner"), BUDGET)
        error = AIServiceError("AI service returned HTTP 400.")
        error.__cause__ = HTTPError(API_URL, 400, "json_validate_failed", {}, None)
        first = {"direction": "Heat the oil.", "ingredient_ids": [2]}
        second = {"direction": "Simmer the chickpeas in the hot oil.", "ingredient_ids": [1]}
        ask.side_effect = [
            error, {"steps": [first, dict(second, ingredient_ids=[1, 2])]}, {"steps": [first, second]},
        ]
        final = recipe_generator.write_final_steps(recipe, query)
        self.assertIn("(1 tbsp olive oil)", final["RecipeInstructions"][0])
        self.assertIn("repeats a measurement", json.loads(ask.call_args_list[2].args[1])["revise"])

    @patch("services.preference_parser.ask_model")
    def test_final_steps_cannot_use_ingredient_label_as_poultry_cooking_check(self, ask):
        recipe = recipe_generator.to_recipe(model_recipe(ingredients=[
            {"quantity": "170 g", "name": "skinless chicken breast", "grams": 170, "usda_name": "chicken breast raw"},
        ]), "Lunch")
        query = recipe_finder.build_query(default_filters("Lunch"), BUDGET)
        ask.return_value = {
            "steps": [
                {"direction": "Cook until a thermometer reads 165°F.", "ingredient_ids": [1]},
                {"direction": "Serve warm.", "ingredient_ids": []},
            ],
        }
        with self.assertRaisesRegex(AIServiceError, "skinless chicken breast"):
            recipe_generator.write_final_steps(recipe, query)


@patch.dict(os.environ, {"GROQ_API_KEY": "test-key"})
@patch("services.preference_parser.time.sleep")  # don't really wait in tests
@patch("services.preference_parser.urlopen")
class GenerateTests(unittest.TestCase):
    def test_returns_a_recipe(self, urlopen, sleep):
        urlopen.return_value = groq_answer(model_recipe())
        recipe = recipe_generator.generate_recipe("chickpeas", "Dinner", BUDGET, vegan_query())
        self.assertEqual(recipe["Name"], "Chickpea Curry")
        body = json.loads(urlopen.call_args.args[0].data)
        self.assertIn("Never use: Peanuts, mushroom", body["messages"][1]["content"])
        self.assertEqual(body["response_format"]["json_schema"]["schema"], recipe_generator.RECIPE_SCHEMA)
        # a long recipe must not be cut off at Groq's default length
        self.assertEqual(body["max_completion_tokens"], recipe_generator.MAX_TOKENS)

    def test_tries_again_when_a_rule_is_broken(self, urlopen, sleep):
        bad = model_recipe(ingredients=[{"quantity": "2", "name": "eggs", "grams": 50, "usda_name": "eggs"}])
        urlopen.side_effect = [groq_answer(bad), groq_answer(model_recipe())]
        recipe = recipe_generator.generate_recipe("chickpeas", "Dinner", BUDGET, vegan_query())
        self.assertEqual(recipe["RecipeIngredientParts"], ["chickpeas", "olive oil"])
        retry_prompt = json.loads(urlopen.call_args.args[0].data)["messages"][1]["content"]
        self.assertIn("Your last recipe used Vegan", retry_prompt)

    def test_retries_recipe_when_raw_chicken_has_no_cooking_step(self, urlopen, sleep):
        query = recipe_finder.build_query(default_filters("Dinner"), BUDGET)
        ingredients = [{"quantity": "150 g", "name": "boneless chicken breast", "grams": 150,
                        "usda_name": "chicken breast raw"}]
        missing = model_recipe(ingredients=ingredients)
        unsafe = model_recipe(ingredients=ingredients, instructions=["Sear the chicken until golden.", "Serve warm."])
        corrected = model_recipe(ingredients=ingredients, instructions=[
            "Cook the chicken until a thermometer reads 165°F in the thickest part.",
            "Slice and serve.",
        ])
        urlopen.side_effect = [groq_answer(answer) for answer in (missing, unsafe, corrected)]
        recipe = recipe_generator.generate_recipe("chicken masala", "Dinner", BUDGET, query)
        self.assertEqual(recipe["RecipeInstructions"], corrected["instructions"])
        self.assertEqual(urlopen.call_count, 3)
        retry_prompt = json.loads(urlopen.call_args.args[0].data)["messages"][1]["content"]
        self.assertIn("Missing explicit cooking or doneness instructions for boneless chicken breast", retry_prompt)

    def test_gives_up_when_every_recipe_breaks_a_rule(self, urlopen, sleep):
        bad = model_recipe(ingredients=[{"quantity": "100 g", "name": "chicken", "grams": 50, "usda_name": "chicken"}])
        urlopen.side_effect = [groq_answer(bad)] * recipe_generator.MAX_ATTEMPTS
        with self.assertRaises(AIServiceError):
            recipe_generator.generate_recipe("chickpeas", "Dinner", BUDGET, vegan_query())

    def test_tries_again_when_groq_rejects_the_answer(self, urlopen, sleep):
        # Groq answers 400 when the model's JSON leaves out a field
        rejected = HTTPError(API_URL, 400, "json_validate_failed", {}, None)
        urlopen.side_effect = [rejected, groq_answer(model_recipe())]
        with self.assertLogs("services.recipe_generator", "WARNING"):
            recipe = recipe_generator.generate_recipe("chickpeas", "Dinner", BUDGET, vegan_query())
        self.assertEqual(recipe["Name"], "Chickpea Curry")

    def test_recipe_timeout_is_retried_once(self, urlopen, sleep):
        urlopen.side_effect = TimeoutError
        with self.assertRaises(AIServiceError):
            recipe_generator.generate_recipe("chickpeas", "Dinner", BUDGET, vegan_query())
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(urlopen.call_args.kwargs["timeout"], recipe_generator.TIMEOUT_SECONDS)

    def test_needs_api_key(self, urlopen, sleep):
        with patch.dict(os.environ, {"GROQ_API_KEY": ""}):
            with self.assertRaises(AIServiceError):
                recipe_generator.generate_recipe("chickpeas", "Dinner", BUDGET, vegan_query())
        urlopen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
