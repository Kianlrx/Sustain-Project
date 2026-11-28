# Checks an AI recipe's nutrition against USDA FoodData Central (SCRUM-20).
# Each ingredient is matched to a USDA food, its nutrition is added up by weight,
# and the total is compared with the meal's calorie budget.

import csv
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

from services import preference_parser, usda
from services.preference_parser import AIServiceError

NUTRIENTS = ["calories", "protein_g", "carbs_g", "fat_g"]
# the recipe columns that hold each nutrient
COLUMNS = {"calories": "Calories", "protein_g": "ProteinContent", "carbs_g": "CarbohydrateContent", "fat_g": "FatContent"}

CALORIE_TOLERANCE = 0.10  # verified when USDA calories are within 10% of the budget (SCRUM-37)
PORTION_RANGE = (0.5, 1.5)  # further off than that but fixable by making a bit more or less
MIN_MATCH = 0.6  # share of the ingredient's words a USDA food needs when there is no AI to pick
MAX_OPTIONS = 8  # USDA foods shown to the AI for each ingredient
CORE_TYPES = ["Foundation", "SR Legacy"]  # USDA's own lab data, tried before branded foods
# everyday USDA foods bundled with the app, because USDA's search ranks some of them badly ("milk" finds crackers first)
COMMON_FOODS = Path(__file__).resolve().parents[1] / "assets" / "common_usda_foods.csv"
FREE_FOODS = {"water", "ice"}  # no calories, so not looked up
PREP_WORDS = {
    "fresh", "chopped", "minced", "diced", "sliced", "finely", "roughly", "peeled", "crushed", "ground",
    "grated", "shredded", "large", "medium", "small", "cut", "piece", "optional", "taste", "garnish", "drained",
    "cubed", "pitted", "halved", "rinsed", "trimmed", "into", "and",
}

STATUS_TEXT = {
    "verified": "USDA verified",
    "adjusted": "USDA verified, portion adjusted",
    "flagged": "USDA checked, off budget",
    "unverified": "Not verified",
}

# The AI only picks which USDA food is the same as each ingredient; the numbers always come from USDA.
MATCH_PROMPT = """You match recipe ingredients to foods in the USDA FoodData Central database.
For each ingredient, pick the closest option that is the same food.
Raw vs cooked and dry vs canned matter, so pick the right form when there is one.
Small differences are fine: fresh vs ready-made, light vs regular, a brand vs a plain food, a different variety.
Prefer plain foods over mixes and dishes. Answer 0 only if every option is a different food.
Answer for every ingredient with its number and the number of the option you picked."""
MATCH_SCHEMA = {
    "type": "object",
    "properties": {
        "choices": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"ingredient": {"type": "integer"}, "option": {"type": "integer"}},
                "required": ["ingredient", "option"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["choices"],
    "additionalProperties": False,
}

logger = logging.getLogger(__name__)


def _words(text):
    # lowercase words of 3+ letters, with plurals made singular so "tomatoes" matches "tomato"
    words = set()
    for word in re.findall(r"[a-z]+", text.lower()):
        if word.endswith("ies") and len(word) > 4:
            word = word[:-3] + "y"
        elif word.endswith("oes"):
            word = word[:-2]
        elif word.endswith("s") and not word.endswith("ss") and len(word) > 3:
            word = word[:-1]
        if len(word) > 2:
            words.add(word)
    return words


def match_score(name, description):
    """Share of the ingredient's words found in the USDA food's description."""
    # how it is cut or prepared doesn't change the food, so those words don't have to match
    wanted = (_words(name) - PREP_WORDS) or _words(name)
    return len(wanted & _words(description)) / max(len(wanted), 1)


def _per_100g(food):
    # USDA search results give nutrients per 100 g, for branded foods too
    nutrients = usda._food_nutrients(food)
    if nutrients["calories"] <= 0:
        # some lab foods list no energy, so work it out from the macros
        nutrients["calories"] = 4 * nutrients["protein_g"] + 4 * nutrients["carbs_g"] + 9 * nutrients["fat_g"]
    return nutrients


def _head(name):
    # the ingredient's first real word, which is the food itself ("coconut" in "coconut milk light")
    words = [word for word in re.findall(r"[a-z]+", name.lower()) if _words(word) - PREP_WORDS]
    return _words(words[0]) if words else set()


def _rank(name, option):
    # USDA puts the main food before the first comma, so "Milk, whole" beats "Crackers, milk"
    named_first = bool(_head(name) & _words(option["description"].split(",")[0]))
    # most matching words first, then USDA's own order (its best search results come first)
    return (-(option["score"] + (0.5 if named_first else 0)), option["order"])


def _closest(name, foods, first_order=0):
    # foods that share at least one word with the ingredient, keeping USDA's order
    return [
        {"fdc_id": str(food["fdcId"]), "description": food.get("description", ""), "score": score,
         "order": first_order + order, "per_100g": _per_100g(food)}
        for order, food in enumerate(foods)
        if (score := match_score(name, food.get("description", ""))) > 0
    ]


@lru_cache(maxsize=1)
def _common_foods():
    with COMMON_FOODS.open(encoding="utf-8") as file:
        return [
            {"fdcId": row["fdc_id"], "description": row["name"],
             "per_100g": {key: float(row[key]) for key in NUTRIENTS}}
            for row in csv.DictReader(file)
        ]


@lru_cache(maxsize=512)
def find_options(name):
    """USDA foods that might be this ingredient, closest first (SCRUM-35)."""
    common = [
        {"fdc_id": str(food["fdcId"]), "description": food["description"], "score": score,
         "order": -100 + order, "per_100g": food["per_100g"]}
        for order, food in enumerate(_common_foods())
        if (score := match_score(name, food["description"])) > 0
    ]
    options = common + _closest(name, usda.search_raw_foods(name, page_size=25, data_types=CORE_TYPES))
    if not options or max(option["score"] for option in options) < MIN_MATCH:
        # USDA's lab data has nothing close, so look at every food type, branded ones too
        options += _closest(name, usda.search_raw_foods(name, page_size=25), first_order=100)
    # the same food can come back from both searches
    unique = {option["fdc_id"]: option for option in options}
    return tuple(sorted(unique.values(), key=lambda option: _rank(name, option))[:MAX_OPTIONS])


def _options_for(name):
    if _words(name) <= FREE_FOODS:
        return "free"
    return find_options(name)


def pick_matches(names, options):
    """The chosen USDA food for each ingredient, or None. The AI picks, or the best word match if it can't."""
    asked = [index for index, choices in enumerate(options) if choices]
    picks = [None] * len(names)
    if not asked:
        return picks
    prompt = "\n".join(
        f"{number}. {names[index]}\n" + "\n".join(f"   {option}) {food['description']}" for option, food in enumerate(options[index], 1))
        for number, index in enumerate(asked, 1)
    )
    # without the AI, only a close word match counts
    choices = [1 if options[index][0]["score"] >= MIN_MATCH else 0 for index in asked]
    try:
        answer = preference_parser.ask_model(MATCH_PROMPT, prompt, "usda_matches", MATCH_SCHEMA, 30, 2048)["choices"]
        for item in answer:
            number, option = item["ingredient"], item["option"]
            # ignore answers for ingredients or options that don't exist
            if 1 <= number <= len(asked) and 0 <= option <= len(options[asked[number - 1]]):
                choices[number - 1] = option
    except (AIServiceError, KeyError, TypeError) as error:
        logger.warning("Matching USDA foods by words only: %s", error)
    for choice, index in zip(choices, asked):
        picks[index] = options[index][choice - 1] if choice else None
    return picks


def verify_recipe(recipe, budget):
    """Return a copy of the recipe with a USDA verification result and, if checked, USDA nutrition."""
    names = recipe["IngredientUSDANames"]
    grams = recipe["IngredientGrams"]
    try:
        # look the ingredients up at the same time so it doesn't take as long
        with ThreadPoolExecutor(max_workers=8) as pool:
            options = list(pool.map(_options_for, names))
    except (usda.USDAError, ValueError):
        # USDA is down or refused, so the recipe stays unverified instead of failing (SCRUM-118)
        return _with_result(recipe, "unverified", reason="USDA could not be reached, so this uses the AI's estimate.")

    free = [choices == "free" for choices in options]
    picks = pick_matches(names, [() if is_free else choices for is_free, choices in zip(free, options)])
    checks = []
    for is_free, food, weight in zip(free, picks, grams):
        if is_free:
            checks.append({"food": "Water", "nutrients": dict.fromkeys(NUTRIENTS, 0.0)})
        elif food:
            # scale the per-100 g values to the ingredient's weight
            checks.append({"food": food["description"], "nutrients": {k: food["per_100g"][k] * weight / 100 for k in NUTRIENTS}})
        else:
            checks.append(None)

    rows = [
        {"ingredient": part, "grams": round(weight), "usda_food": check["food"] if check else "No match",
         "calories": round(check["nutrients"]["calories"]) if check else None}
        for part, weight, check in zip(recipe["RecipeIngredientParts"], grams, checks)
    ]
    unmatched = [part for part, check in zip(recipe["RecipeIngredientParts"], checks) if check is None]
    if unmatched:
        # an ingredient USDA can't check means the total can't be trusted (SCRUM-118)
        return _with_result(recipe, "unverified", rows=rows,
                            reason=f"No USDA match for {', '.join(unmatched)}, so this uses the AI's estimate.")

    # add up every ingredient's USDA nutrition (SCRUM-36)
    totals = {key: sum(check["nutrients"][key] for check in checks) for key in NUTRIENTS}
    target = budget["calories"]
    portion = target / totals["calories"] if totals["calories"] > 0 else 0
    if abs(totals["calories"] - target) <= target * CALORIE_TOLERANCE:
        status, reason = "verified", "USDA calories are within 10% of this meal's budget."
        portion = 1.0
    elif PORTION_RANGE[0] <= portion <= PORTION_RANGE[1]:
        status = "adjusted"
        reason = (f"USDA puts the full recipe at {round(totals['calories']):,} kcal, "
                  f"so use {round(portion * 100)}% of each ingredient to fit this meal.")
    else:
        status, reason = "flagged", f"USDA puts this at {round(totals['calories']):,} kcal, too far from the {target:,} kcal budget."
        portion = 1.0
    totals = {key: value * portion for key, value in totals.items()}
    return _with_result(recipe, status, rows=rows, reason=reason, totals=totals, portion=portion)


def _with_result(recipe, status, rows=(), reason="", totals=None, portion=1.0):
    recipe = dict(recipe)
    recipe["Verification"] = {
        "status": status,
        "label": STATUS_TEXT[status],
        "reason": reason,
        "portion": round(portion, 2),
        "ingredients": list(rows),
        # keep the AI's own numbers so they can be compared
        "ai_estimate": {key: recipe[COLUMNS[key]] for key in NUTRIENTS},
    }
    if totals:
        # show USDA's numbers instead of the AI's once they are checked
        for key in NUTRIENTS:
            recipe[COLUMNS[key]] = round(totals[key], 1)
    recipe["Verified"] = status in ("verified", "adjusted")
    return recipe
