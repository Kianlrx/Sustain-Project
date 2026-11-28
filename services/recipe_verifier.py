# Checks an AI recipe's nutrition against USDA FoodData Central (SCRUM-20).
# Each ingredient is matched to a USDA food, its nutrition is added up by weight,
# and the total is compared with the meal's calorie budget.

import re
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

from services import usda

NUTRIENTS = ["calories", "protein_g", "carbs_g", "fat_g"]
# the recipe columns that hold each nutrient
COLUMNS = {"calories": "Calories", "protein_g": "ProteinContent", "carbs_g": "CarbohydrateContent", "fat_g": "FatContent"}

CALORIE_TOLERANCE = 0.10  # verified when USDA calories are within 10% of the budget (SCRUM-37)
PORTION_RANGE = (0.75, 1.25)  # further off than that but fixable by eating a bit more or less
MIN_MATCH = 0.6  # share of the ingredient's words a USDA food must have to count as a match
CORE_TYPES = ["Foundation", "SR Legacy"]  # USDA's own lab data, tried before branded foods
FREE_FOODS = {"water", "ice"}  # no calories, so not looked up

STATUS_TEXT = {
    "verified": "USDA verified",
    "adjusted": "USDA verified, portion adjusted",
    "flagged": "USDA checked, off budget",
    "unverified": "Not verified",
}


def _words(text):
    # lowercase words of 3+ letters, with plurals made singular so "onions" matches "onion"
    words = re.findall(r"[a-z]+", text.lower())
    return {word[:-1] if word.endswith("s") and len(word) > 3 else word for word in words if len(word) > 2}


def match_score(name, description):
    """Share of the ingredient's words found in the USDA food's description."""
    wanted = _words(name)
    return len(wanted & _words(description)) / max(len(wanted), 1)


def _per_100g(food):
    # USDA search results give nutrients per 100 g, for branded foods too
    nutrients = usda._food_nutrients(food)
    if nutrients["calories"] <= 0:
        # some lab foods list no energy, so work it out from the macros
        nutrients["calories"] = 4 * nutrients["protein_g"] + 4 * nutrients["carbs_g"] + 9 * nutrients["fat_g"]
    return nutrients


@lru_cache(maxsize=512)
def find_food(name):
    """The best USDA food for an ingredient name, or None if nothing is close enough (SCRUM-35)."""
    for data_types in (CORE_TYPES, None):
        foods = usda.search_raw_foods(name, page_size=25, data_types=data_types)
        if foods:
            # most matching words wins, then the shortest (plainest) description
            best = max(foods, key=lambda food: (match_score(name, food.get("description", "")), -len(food.get("description", ""))))
            if match_score(name, best.get("description", "")) >= MIN_MATCH:
                return {"fdc_id": str(best["fdcId"]), "description": best.get("description", ""), "per_100g": _per_100g(best)}
    return None


def _check_ingredient(item):
    name, grams = item
    if _words(name) <= FREE_FOODS:
        return {"food": "Water", "nutrients": dict.fromkeys(NUTRIENTS, 0.0)}
    food = find_food(name)
    if food is None:
        return None
    # scale the per-100 g values to the ingredient's weight
    nutrients = {key: food["per_100g"][key] * grams / 100 for key in NUTRIENTS}
    return {"food": food["description"], "fdc_id": food["fdc_id"], "nutrients": nutrients}


def verify_recipe(recipe, budget):
    """Return a copy of the recipe with a USDA verification result and, if checked, USDA nutrition."""
    names = recipe["IngredientUSDANames"]
    grams = recipe["IngredientGrams"]
    try:
        # look the ingredients up at the same time so it doesn't take as long
        with ThreadPoolExecutor(max_workers=8) as pool:
            checks = list(pool.map(_check_ingredient, zip(names, grams)))
    except (usda.USDAError, ValueError):
        # USDA is down or refused, so the recipe stays unverified instead of failing (SCRUM-118)
        return _with_result(recipe, "unverified", reason="USDA could not be reached, so this uses the AI's estimate.")

    rows = [
        {"ingredient": part, "grams": round(weight), "usda_food": check["food"] if check else "No match",
         "calories": round(check["nutrients"]["calories"]) if check else None}
        for part, weight, check in zip(recipe["RecipeIngredientParts"], grams, checks)
    ]
    unmatched = [part for part, check in zip(recipe["RecipeIngredientParts"], checks) if check is None]
    if unmatched:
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
        reason = f"Use {round(portion * 100)}% of each ingredient to fit this meal's budget."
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
