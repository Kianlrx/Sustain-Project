# Generates a recipe with the AI model when the recipe database has no good match
# (SCRUM-18), and gives it back in the same format as the food.com recipes.

import logging
import re
import uuid

import pandas as pd

from services import preference_parser, recipe_finder, recipe_search
from services.preference_parser import AIServiceError

TIMEOUT_SECONDS = 30  # a whole recipe takes longer to write than search filters
MAX_TOKENS = 4096  # room for a long ingredient list without the answer being cut off
MIN_STEPS = 2  # a recipe in fewer steps is missing its method
MAX_ATTEMPTS = 3  # try again if an answer is broken or breaks the user's allergens or diets

SYSTEM_PROMPT = """You write one recipe for one serving that fits a person's meal budget and food rules.
Never use an ingredient from the "never use" list, even in small amounts. Follow every diet listed.

Return every one of these fields:
- name: the recipe's name.
- cook_minutes: total minutes to make it.
- calories, protein_g, carbs_g, fat_g, fiber_g: your honest estimate for one serving of the recipe you wrote.
  Get them as close to the budget as you can, but do not copy the budget if the recipe does not match it.
- ingredients: each with
  - quantity: an exact amount, e.g. "150 g", "1 tbsp", "2".
  - name: the ingredient name without the quantity.
  - grams: the weight of that quantity in grams, e.g. 1 tbsp olive oil is 13.5.
  - usda_name: 1 to 3 plain words to search the USDA food database for it, the food first and then its form,
    e.g. "chickpeas canned", "olive oil", "cumin", "tomatoes raw", "quinoa cooked". No brands or cutting words.
  For pasta, rice, grains, lentils and beans, always say dry or cooked in the name and usda_name,
  and give the grams for that form, e.g. "80 g dry spaghetti" is "spaghetti dry".
- instructions: every step from start to serving, one short step per item, usually 4 to 8 steps."""

# The user's constraints go into the {slots} of this template (SCRUM-33).
PROMPT_TEMPLATE = """Meal: {meal}
What they feel like: {craving}
Budget for this meal: {calories} kcal, {protein} g protein, {carbs} g carbs, {fat} g fat
Macro wishes: {macro_wishes}
Most cooking time: {cook_time}
Cooking skill: {skill}
Diets: {diets}
Never use: {never_use}"""

# Shape of the JSON the model must return
RECIPE_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "cook_minutes": {"type": "integer"},
        # numbers come before the long lists so the model doesn't skip them at the end
        "calories": {"type": "number"},
        "protein_g": {"type": "number"},
        "carbs_g": {"type": "number"},
        "fat_g": {"type": "number"},
        "fiber_g": {"type": "number"},
        "ingredients": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "quantity": {"type": "string"},
                    "name": {"type": "string"},
                    "grams": {"type": "number"},
                    "usda_name": {"type": "string"},
                },
                "required": ["quantity", "name", "grams", "usda_name"],
                "additionalProperties": False,
            },
        },
        "instructions": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "name", "cook_minutes", "calories", "protein_g", "carbs_g", "fat_g", "fiber_g",
        "ingredients", "instructions",
    ],
    "additionalProperties": False,
}

MACRO_WISHES = {"high_protein": "high protein", "low_carb": "low carb", "low_fat": "low fat"}

logger = logging.getLogger(__name__)


def build_prompt(craving, slot, budget, query):
    """Fill the template with the user's constraints."""
    args = recipe_finder._find_args(query)
    wishes = [MACRO_WISHES[key] for key in MACRO_WISHES if args.get(key)]
    minutes = args.get("max_cook_minutes")
    return PROMPT_TEMPLATE.format(
        meal="Snacks" if slot == "Snack" else slot,
        craving=craving or "anything",
        calories=budget["calories"],
        protein=budget.get("protein_g", "any"),
        carbs=budget.get("carbs_g", "any"),
        fat=budget.get("fat_g", "any"),
        macro_wishes=", ".join(wishes) or "none",
        cook_time=f"{int(minutes)} minutes" if minutes else "any",
        skill=args["skill"],
        diets=", ".join(args["diets"]) or "none",
        never_use=", ".join(args["allergens"]) or "nothing",
    )


def to_recipe(raw, slot):
    """Turn the model's answer into a recipe with the food.com dataset's column names (SCRUM-34)."""
    try:
        name = raw["name"].strip()
        minutes = int(raw["cook_minutes"])
        parts = [item["name"].strip() for item in raw["ingredients"]]
        quantities = [item["quantity"].strip() for item in raw["ingredients"]]
        grams = [float(item["grams"]) for item in raw["ingredients"]]
        usda_names = [item["usda_name"].strip() or item["name"].strip() for item in raw["ingredients"]]
        steps = [step.strip() for step in raw["instructions"] if step.strip()]
        nutrition = {key: float(raw[key]) for key in ["calories", "protein_g", "carbs_g", "fat_g", "fiber_g"]}
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise AIServiceError("AI recipe is missing some of its parts.") from error
    # a recipe needs a name, ingredients, steps and sensible numbers
    if not name or not parts or not all(parts) or len(steps) < MIN_STEPS or not 0 < minutes <= 24 * 60:
        raise AIServiceError("AI recipe is incomplete.")
    if nutrition["calories"] <= 0 or any(value < 0 for value in [*nutrition.values(), *grams]):
        raise AIServiceError("AI recipe has impossible nutrition values.")
    return {
        "RecipeId": f"ai-{uuid.uuid4().hex[:12]}",
        "Name": name[:120],
        "RecipeCategory": slot,
        "Keywords": [],
        "Images": [],
        "CookTime": f"PT{minutes}M",
        "TotalTime": f"PT{minutes}M",
        "RecipeIngredientQuantities": quantities,
        "RecipeIngredientParts": parts,
        "RecipeInstructions": steps,
        # used to check the nutrition against USDA (services/recipe_verifier.py)
        "IngredientGrams": grams,
        "IngredientUSDANames": usda_names,
        "RecipeServings": 1,
        "Calories": nutrition["calories"],
        "ProteinContent": nutrition["protein_g"],
        "CarbohydrateContent": nutrition["carbs_g"],
        "FatContent": nutrition["fat_g"],
        "FiberContent": nutrition["fiber_g"],
        # only plants are asked for when the user is vegan, so no cholesterol is assumed
        "CholesterolContent": 0.0,
        "Source": "AI",
        # nutrition is the model's estimate until it is checked against USDA (SCRUM-20)
        "Verified": False,
    }


def rule_breaks(recipe, query):
    """The user's allergens, diets and avoided words that the recipe breaks, using the dataset's own tags."""
    tagged = recipe_search.add_tags(pd.DataFrame([recipe])).iloc[0]
    broken = [diet for diet in preference_parser.DIETS if query.get(diet) == 1 and tagged[diet] != 1]
    broken += [
        allergen for allergen in recipe_search.ALLERGEN_WORDS
        if query.get(recipe_search.free_column(allergen)) == 1 and tagged[recipe_search.free_column(allergen)] != 1
    ]
    text = " ".join([recipe["Name"], *recipe["RecipeIngredientParts"], *recipe["RecipeInstructions"]]).lower()
    for word in query.get("exclude_words", {}).get("words", []):
        # whole words only, so "nut" does not match "nutmeg"
        if re.search(r"\b" + re.escape(word) + r"s?\b", text):
            broken.append(word)
    return broken


def generate_recipe(craving, slot, budget, query):
    """Ask the AI for a recipe that fits. Raises AIServiceError if it cannot give a safe one."""
    prompt = build_prompt(craving, slot, budget, query)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            raw = preference_parser.ask_model(SYSTEM_PROMPT, prompt, "recipe", RECIPE_SCHEMA, TIMEOUT_SECONDS, MAX_TOKENS)
            recipe = to_recipe(raw, slot)
        except AIServiceError as error:
            # the model sometimes leaves out a field, so a bad answer is tried again
            if attempt == MAX_ATTEMPTS or not preference_parser.get_api_key():
                raise
            logger.warning("AI recipe failed (%s), attempt %s", error, attempt)
            continue
        broken = rule_breaks(recipe, query)
        if not broken:
            return recipe
        logger.warning("AI recipe broke the user's rules (%s), attempt %s", ", ".join(broken), attempt)
        # tell the model what went wrong before it tries again
        prompt += f"\nYour last recipe used {', '.join(broken)}. Leave those out completely."
    raise AIServiceError("AI could not make a recipe that fits your allergens and diets.")
