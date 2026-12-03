# Generates a recipe with the AI model when the recipe database has no good match
# (SCRUM-18), and gives it back in the same format as the food.com recipes.

import json
import logging
import re
import uuid
from math import isfinite
from urllib.error import HTTPError

import pandas as pd

from services import preference_parser, recipe_finder, recipe_search
from services.preference_parser import AIServiceError

TIMEOUT_SECONDS = 20
MAX_TOKENS = 4096
MAX_INGREDIENTS = 10
MIN_STEPS = 2  # a recipe in fewer steps is missing its method
MAX_ATTEMPTS = 3  # try again if an answer is broken or breaks the user's allergens or diets
POULTRY_WORDS = {"chicken", "turkey", "duck", "goose", "poultry", "quail", "pheasant"}
COOKING_ACTION = re.compile(r"\b(?:cook|pan[- ]?fry|fry|bake|roast|grill|sear|simmer|boil|poach|steam|saut[eé]|braise)\b", re.I)
POULTRY_TEMPERATURE = re.compile(r"\b(?:165\s*°?\s*f|(?:74|73\.9)\s*°?\s*c)\b", re.I)
PRECOOKED_WORDS = {"cooked", "precooked", "canned", "tinned", "rotisserie"}
MEASURED_AMOUNT = re.compile(
    r"(?:\d|[¼½¾⅓⅔⅛])\s*(?:g|grams?|kg|mg|ml|liters?|litres?|oz|ounces?|lbs?|pounds?|"
    r"tsp|tbsp|teaspoons?|tablespoons?|cups?|cloves?|pinch(?:es)?)\b",
    re.I,
)
PREPARATION_WORDS = {"raw", "fresh", "cooked", "chopped", "diced", "sliced", "minced", "grated", "drained"}
INGREDIENT_QUALIFIERS = {"white", "brown", "basmati", "boneless", "skinless", "plain", "low", "fat", "nonfat", "ground"}
FINAL_STEPS_SCHEMA = {
    "type": "object",
    "properties": {
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "direction": {"type": "string"},
                    "ingredient_ids": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["direction", "ingredient_ids"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["steps"],
    "additionalProperties": False,
}
ANIMAL_CONDIMENT_WORDS = {"stock", "broth", "bouillon", "sauce", "extract", "flavoring", "flavouring"}
ANIMAL_INGREDIENT_WORDS = set(recipe_search.MEAT_WORDS) - {
    "broth", "stock", "roast", "worcestershire", "gelatin", "lard",
} | {"egg"}

SUBSTITUTION_PROMPT = """Suggest up to three distinct substitutes for the unavailable ingredient in this recipe.
Follow the listed diets and avoid every excluded ingredient. Choose substitutes that serve the same
cooking purpose and keep the meal as close as practical to its nutrition targets. Consider the original
ingredient's preparation and weight. Give each substitute's name, the amount to use for this recipe,
and one short note on how to use it or what will change. Return an empty list if no suitable substitute exists."""
SUBSTITUTION_FIELDS = ("name", "quantity", "note")
SUBSTITUTION_SCHEMA = {
    "type": "object",
    "properties": {
        "alternatives": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {key: {"type": "string"} for key in SUBSTITUTION_FIELDS},
                "required": list(SUBSTITUTION_FIELDS),
                "additionalProperties": False,
            },
        },
    },
    "required": ["alternatives"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = f"""You write one recipe for one serving that fits a person's meal budget and food rules.
Never use an ingredient from the "never use" list, even in small amounts. Follow every diet listed.

Plan one flavorful serving. Aim for 6 ingredients and never exceed {MAX_INGREDIENTS} rows.
Every row counts, including oil, water, salt, spices and garnishes. For example, a protein, a starch,
one vegetable, oil, and two seasonings make six ingredients. Use one primary protein and at
most one main starch unless requested otherwise. Use a spice or spice blend for a curry and pick only the
seasonings the dish needs.

Adjust the core ingredients to approach the nutrition targets. Keep oil and seasonings appropriate for
one serving and include them in the totals. For a low-fat dish, about 1 tsp oil (4.5 g) is often enough.
Use about 1/4 tsp fine table salt (1.5 g) or less depending on the other ingredients. Give fractional gram
weights for small amounts, such as 0.5 g cumin. Keep cooking measures consistent with gram weights.
For curries, briefly bloom ground spices over gentle heat and add moist ingredients before they scorch.
List each ingredient once per preparation state, summing quantities used at multiple steps.

Return every one of these fields:
- name: the recipe's name.
- cook_minutes: total minutes to make it.
- calories, protein_g, carbs_g, fat_g, fiber_g: your honest estimate for one serving of the recipe you wrote.
  Estimate nutrition from the listed ingredient weights. Adjust the main ingredient quantities to get close to the budget,
  and report the nutrition those quantities actually provide. Sanity-check the estimate against roughly
  4 kcal/g for protein and carbohydrate and 9 kcal/g for fat, allowing for fiber and normal variation.
- ingredients: each with
  - quantity: an exact amount, e.g. "150 g", "1 tbsp", "2".
  - name: the ingredient name without the quantity.
  - grams: the weight of that quantity in grams, e.g. 1 tbsp olive oil is 13.5.
  - usda_name: 1 to 3 plain words to search the USDA food database for it, the food first and then its form,
    e.g. "chickpeas canned", "olive oil", "cumin", "tomatoes raw", "quinoa cooked". No brands or cutting words.
  For pasta, rice, grains, lentils and beans, always say dry or cooked in the name and usda_name,
  and give the grams for that form, e.g. "80 g dry spaghetti" is "spaghetti dry".
- instructions: every step from start to serving, one short step per item, usually 4 to 8 steps.
  Use every listed ingredient and name it in the step that first uses it. Leave ingredient measurements
  to the ingredient list so the app can insert the final amounts. For a split, say how to divide the amount
  and where the rest goes. Include times and temperatures. Use only the listed ingredients.
  Explicitly name each raw animal ingredient in the step that cooks it.
  Give an appropriate method and a safe doneness check for that food. For poultry, name the poultry,
  the cooking action, and a thermometer reading of at least 165°F (74°C) in the same step."""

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

MACRO_WISHES = {
    "high_protein": "high protein (at least 30% of calories from protein)",
    "low_carb": "low carb (less than 26% of calories from carbohydrates)",
    "low_fat": "low fat (no more than 30% of calories from fat)",
}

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
    if len(parts) > MAX_INGREDIENTS:
        raise AIServiceError(
            f"Use at most {MAX_INGREDIENTS} ingredients in total, including pantry ingredients. "
            "Simplify the dish to about six ingredients."
        )
    if (nutrition["calories"] <= 0 or any(not isfinite(value) or value < 0 for value in nutrition.values())
            or any(not isfinite(weight) or weight <= 0 for weight in grams)):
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


def missing_cooking_steps(recipe):
    """Find common raw animal ingredients without an explicit cooking step."""
    missing = []
    for part, usda_name in zip(recipe["RecipeIngredientParts"], recipe["IngredientUSDANames"]):
        words = set(re.findall(r"[a-z]+", f"{part} {usda_name}".lower()))
        animal = {word for word in ANIMAL_INGREDIENT_WORDS if word in words or f"{word}s" in words}
        if not animal or words & ANIMAL_CONDIMENT_WORDS:
            continue
        if words & PRECOOKED_WORDS and not words & {"raw", "uncooked"}:
            continue
        poultry = bool(animal & POULTRY_WORDS)
        name = re.compile(r"\b(?:" + "|".join(sorted(animal)) + r")s?\b", re.I)
        if not any(
            name.search(step) and COOKING_ACTION.search(step)
            and (not poultry or POULTRY_TEMPERATURE.search(step))
            for step in recipe["RecipeInstructions"]
        ):
            missing.append(part)
    return missing

def _can_retry(error):
    """A timeout or an answer that isn't valid JSON gets one more try. Groq refusing the
    request (wrong key, rate limit or server error) is not retried."""
    cause = error.__cause__
    # Groq answers 400 when the model's JSON doesn't match the schema
    return not isinstance(cause, HTTPError) or cause.code == 400

def write_final_steps(recipe, query, *, reuse_draft=False):
    """Assign finalized amounts to the method, rewriting the directions when needed."""
    ingredients = {
        index: {"name": name, "amount": amount, "form": form}
        for index, (name, amount, form) in enumerate(zip(
            recipe["RecipeIngredientParts"], recipe["RecipeIngredientQuantities"],
            recipe["IngredientUSDANames"], strict=True,
        ), 1)
    }
    if reuse_draft:
        draft = {"steps": [{"direction": step, "ingredient_ids": []} for step in recipe["RecipeInstructions"]]}
        try:
            return _render_final_steps(recipe, query, ingredients, draft)
        except AIServiceError as error:
            logger.debug("Draft cooking directions need rewriting. %s", error)

    constraints = recipe_finder._find_args(query)
    context = {
        "recipe": recipe["Name"],
        "total_minutes": int(recipe["CookTime"][2:-1]),
        "ingredients": ingredients,
        "skill": constraints["skill"],
        "diets": constraints["diets"],
        "excluded_ingredients": constraints["allergens"],
    }
    instructions = (
        'Return a JSON object in this format: {"steps":[{"direction":"Heat the oil in a skillet.",'
        '"ingredient_ids":[2]},{"direction":"Serve warm.","ingredient_ids":[]}]}. '
        "Write complete cooking directions using only the supplied ingredients. Name ingredients naturally "
        "and use their listed preparation states. Across all ingredient_ids lists, include each supplied "
        "ingredient ID exactly once, in the step where its ingredient is first measured or used. "
        "Use an empty list for steps that only use ingredients already measured. "
        "The app will add the ingredient measurements to those steps. Leave measurements and IDs out of the "
        "directions. Include times and temperatures. For a split, say how to divide the full amount and use "
        "both portions, such as adding half to a marinade and serving the rest as a topping. Follow the "
        "supplied time, skill, diets and exclusions, and skip garnishes or other additions absent from the list. "
        "When revising a previous answer, repair the reported issue and preserve the other valid steps. "
        "Explicitly name every raw animal ingredient in the step "
        "where it cooks. For poultry, include the cooking action and a thermometer reading of 165°F (74°C) "
        "in the same step."
    )
    retried = False
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            answer = preference_parser.ask_model(
                instructions, json.dumps(context, ensure_ascii=False), "final_recipe_steps", FINAL_STEPS_SCHEMA,
                TIMEOUT_SECONDS, MAX_TOKENS, attempts=1,
            )
        except AIServiceError as error:
            if retried or attempt == MAX_ATTEMPTS or not _can_retry(error):
                raise
            retried = True
            logger.warning("AI service failed on the cooking directions (%s), trying once more", error)
            context["revise"] = "Return the requested JSON object with a direction and ingredient_ids for every step."
            continue
        try:
            return _render_final_steps(recipe, query, ingredients, answer)
        except AIServiceError as error:
            logger.warning("Final recipe instructions rejected on attempt %s: %s", attempt, error)
            if attempt == MAX_ATTEMPTS:
                raise AIServiceError(f"Could not finish the cooking directions. {error}") from error
            context["revise"] = str(error)
            context["previous_answer"] = answer


def _render_final_steps(recipe, query, ingredients, answer):
    steps = answer.get("steps")
    if not isinstance(steps, list) or len(steps) < MIN_STEPS:
        raise AIServiceError("Write at least two complete cooking steps.")

    directions, step_ids = [], []
    used = set()
    for number, step in enumerate(steps, 1):
        direction = step.get("direction") if isinstance(step, dict) else None
        if not isinstance(direction, str) or not direction.strip():
            raise AIServiceError(f"Write a complete direction for step {number}.")
        if MEASURED_AMOUNT.search(direction) or re.search(r"\bingredient_\d+\b|\[\[", direction):
            raise AIServiceError(f"Remove the ingredient measurements and IDs from step {number}.")
        ids = step.get("ingredient_ids")
        if not isinstance(ids, list) or any(type(key) is not int or key not in ingredients for key in ids):
            raise AIServiceError(f"Use only the supplied integer ingredient IDs in step {number}.")
        if len(set(ids)) != len(ids) or used.intersection(ids):
            raise AIServiceError(f"List each ingredient ID only once. Step {number} repeats a measurement.")
        used.update(ids)
        directions.append(direction.strip())
        step_ids.append(list(ids))

    omitted = []
    missing_ids = ingredients.keys() - used
    if missing_ids:
        names = {key: _ingredient_names(ingredient["name"]) for key, ingredient in ingredients.items()}
        for key in ingredients:
            if key not in missing_ids:
                continue
            step_index = _find_ingredient_step(key, names, directions)
            if step_index is None:
                omitted.append(f"{key} ({ingredients[key]['name']})")
            else:
                step_ids[step_index].append(key)
    if omitted:
        raise AIServiceError(f"Assign ingredient IDs to the steps that use these ingredients: {', '.join(omitted)}.")
    final = dict(recipe, RecipeInstructions=directions)
    missing = missing_cooking_steps(final)
    if missing:
        raise AIServiceError(f"Give an explicit cooking action and doneness check for {', '.join(missing)} in the same step.")
    broken = rule_breaks(final, query)
    if broken:
        raise AIServiceError(f"The cooking directions must comply with these food rules: {', '.join(broken)}.")

    displayed = []
    for direction, ids in zip(directions, step_ids, strict=True):
        amounts = [f"{ingredients[key]['amount']} {ingredients[key]['name']}" for key in ids]
        displayed.append(f"{direction.removesuffix('.')} ({', '.join(amounts)})." if amounts else direction)
    final["RecipeInstructions"] = displayed
    return final


def _ingredient_names(name):
    words = re.findall(r"[^\W\d_]+", name.casefold())
    full = " ".join(word for word in words if word not in PREPARATION_WORDS)
    short = " ".join(word for word in full.split() if word not in INGREDIENT_QUALIFIERS)
    return tuple(dict.fromkeys(filter(None, (full, short))))


def _find_ingredient_step(key, names, directions):
    """Recover a missing ID only when the text already names one distinct ingredient."""
    for name in names[key]:
        if any(f" {name} " in f" {other_name} " for other, aliases in names.items()
               if other != key for other_name in aliases):
            continue
        parts = re.split(r"\s+", name)
        pattern = re.compile(r"\b" + r"[\s,-]+".join(map(re.escape, parts)) + r"(?:s|es)?\b", re.I)
        for index, direction in enumerate(directions):
            if pattern.search(direction):
                return index
    return None


def suggest_substitutes(recipe, index, budget, query):
    """Suggest replacements for one ingredient without editing the recipe."""
    constraints = recipe_finder._find_args(query)
    parts = recipe["RecipeIngredientParts"]
    context = {
        "recipe": recipe["Name"],
        "unavailable": parts[index],
        "quantity": recipe["RecipeIngredientQuantities"][index],
        "grams": recipe["IngredientGrams"][index],
        "other_ingredients": parts[:index] + parts[index + 1:],
        "instructions": recipe["RecipeInstructions"],
        "nutrition_targets": recipe_finder.generation_budget(budget, query),
        "diets": constraints["diets"],
        "excluded_ingredients": constraints["allergens"],
    }
    answer = preference_parser.ask_model(
        SUBSTITUTION_PROMPT, json.dumps(context), "ingredient_substitutes", SUBSTITUTION_SCHEMA,
    )
    alternatives = answer.get("alternatives")
    if not isinstance(alternatives, list):
        raise AIServiceError("The AI returned an invalid list of alternatives.")
    # Keto's net-carb limit applies to the whole meal, so it remains a prompt constraint here.
    ingredient_rules = {key: value for key, value in query.items() if key != "Keto"}
    suggestions = []
    seen = {parts[index].strip().casefold()}
    for item in alternatives:
        if not isinstance(item, dict) or any(
            not isinstance(item.get(key), str) or not item[key].strip() for key in SUBSTITUTION_FIELDS
        ):
            continue
        suggestion = {key: item[key].strip() for key in SUBSTITUTION_FIELDS}
        name = suggestion["name"]
        if name.casefold() in seen:
            continue
        candidate = {
            **recipe, "Name": name, "RecipeCategory": "", "Keywords": [],
            "RecipeIngredientParts": [name], "RecipeInstructions": [suggestion["note"]],
            "RecipeIngredientQuantities": [suggestion["quantity"]],
            "CholesterolContent": 0,
        }
        if rule_breaks(candidate, ingredient_rules):
            continue
        seen.add(name.casefold())
        suggestions.append(suggestion)
        if len(suggestions) == 3:
            break
    return suggestions


def generate_recipe(craving, slot, budget, query):
    """Ask the AI for a recipe that fits. Raises AIServiceError if it cannot give a safe one."""
    prompt = build_prompt(craving, slot, budget, query)
    retried = False
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            raw = preference_parser.ask_model(
                SYSTEM_PROMPT, prompt, "recipe", RECIPE_SCHEMA, TIMEOUT_SECONDS, MAX_TOKENS, attempts=1,
            )
            recipe = to_recipe(raw, slot)
        except AIServiceError as error:
            if retried or attempt == MAX_ATTEMPTS or not preference_parser.get_api_key() or not _can_retry(error):
                raise
            retried = True
            logger.warning("AI recipe failed (%s), trying once more", error)
            prompt += f"\nRevise your answer. {error}"
            continue
        broken = rule_breaks(recipe, query)
        if not broken:
            missing = missing_cooking_steps(recipe)
            if not missing:
                return recipe
            message = f"Missing explicit cooking or doneness instructions for {', '.join(missing)}."
            if attempt == MAX_ATTEMPTS:
                raise AIServiceError(message)
            prompt += f"\nRevise the cooking steps. {message}"
            continue
        logger.warning("AI recipe broke the user's rules (%s), attempt %s", ", ".join(broken), attempt)
        # tell the model what went wrong before it tries again
        prompt += f"\nYour last recipe used {', '.join(broken)}. Leave those out completely."
    raise AIServiceError("AI could not make a recipe that fits your allergens and diets.")
