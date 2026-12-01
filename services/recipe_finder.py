# Find a Recipe (SCRUM-77): turns a craving and a meal slot into a recipe search
# on the food.com recipe database, then ranks the matches by how well they fit
# the slot's share of the day's calories.

import logging
from math import isclose

from services import preference_parser, recipe_search

# every recipe request is written to the app's log with how it was answered (SCRUM-31)
request_log = logging.getLogger(__name__)
if not request_log.handlers:
    request_log.addHandler(logging.StreamHandler())
    request_log.setLevel(logging.INFO)

MEAL_SLOTS = ["Breakfast", "Lunch", "Dinner", "Snack"]
# share of the daily targets each meal gets, in percent (Kian's default split)
DEFAULT_SPLIT = {"Breakfast": 30, "Lunch": 30, "Dinner": 30, "Snack": 10}
SPLIT_STEP = 5

# how close a recipe must be to the meal's budget to count as a match (SCRUM-30)
CALORIE_TOLERANCE = 0.10
MACRO_TOLERANCE = 0.15
MACRO_COLUMNS = {"protein_g": "ProteinContent", "carbs_g": "CarbohydrateContent", "fat_g": "FatContent"}
MACRO_ARGUMENTS = {"protein_g": "protein", "carbs_g": "carbs", "fat_g": "fat"}

FALLBACK_CALORIE_RANGE = (0.6, 1.1)
POOL_SIZE = 60  # recipes fetched from the database before ranking
RESULTS_SHOWN = 5
MAX_RESULTS = 20

# columns searched for exclusion words (see recipe_search.find_recipes)
EXCLUSION_COLUMNS = ["Name", "RecipeIngredientParts", "RecipeInstructions"]


def default_slot(hour):
    """The meal slot that fits the time of day, used when the user has not picked one."""
    if hour < 11:
        return "Breakfast"
    if hour < 16:
        return "Lunch"
    if hour < 21:
        return "Dinner"
    return "Snack"


def adjust_split(split, slot, change):
    """Return a copy of the split with one slot's percentage moved up or down, kept between 0 and 100."""
    split = dict(split)
    split[slot] = min(100, max(0, split[slot] + change))
    return split


def slot_budget(targets, split, slot):
    """The calorie and macro budget for the selected meal."""
    share = split[slot] / 100
    budget = {"calories": round(targets["calories"] * share)}
    for key in MACRO_COLUMNS:
        if key in targets:
            budget[key] = round(targets[key] * share)
    return budget


def nutrition_target_error(filters):
    """Explain when the requested macros alone exceed the requested calories."""
    calories = filters.get("calories")
    if calories is None:
        return None

    required = 0
    details = []
    for key, name, kcal_per_gram in (
        ("protein_g", "protein", 4), ("carbs_g", "carbohydrates", 4), ("fat_g", "fat", 9),
    ):
        grams = filters.get(key)
        if grams:
            required += grams * kcal_per_gram
            details.append(f"{grams:g} g of {name} at {kcal_per_gram} kcal per gram")

    if required > calories and not isclose(required, calories, rel_tol=1e-12):
        return (
            f"These nutrition targets aren't possible. {' + '.join(details)} "
            f"requires {required:g} kcal in total, but you requested {calories:g} kcal. "
            "Increase the calorie target or lower the macro targets."
        )
    return None


def _checked_macros(budget, query):
    # Explicit nutrition targets and macro preferences take priority over the default macro split.
    query = query or {}
    if query.get("macro_preferences") or query.get("Calories", {}).get("explicit") or any(
        column in query for column in MACRO_COLUMNS.values()
    ):
        return {}
    macros = {key: column for key, column in MACRO_COLUMNS.items() if key in budget}
    # keto swaps carbs for fat on purpose, so only protein is checked
    if query.get("Keto") == 1:
        macros.pop("carbs_g", None)
        macros.pop("fat_g", None)
    return macros


def passes_threshold(recipe, budget, query=None):
    """True if the recipe is close enough to the meal's budget to count as a match (SCRUM-30)."""
    query = query or {}
    calories = query.get("Calories", {})
    calorie_range = (calories["min"], calories["max"]) if calories.get("explicit") else _around(
        budget["calories"], CALORIE_TOLERANCE
    )
    if not calorie_range[0] <= recipe["Calories"] <= calorie_range[1]:
        return False
    for column in MACRO_COLUMNS.values():
        if column in query and not query[column]["min"] <= recipe[column] <= query[column]["max"]:
            return False
    for key, column in _checked_macros(budget, query).items():
        # each macro must be within 15% of the meal's budget
        if abs(recipe[column] - budget[key]) > budget[key] * MACRO_TOLERANCE:
            return False
    return True


def _around(value, tolerance):
    return (value * (1 - tolerance), value * (1 + tolerance))


def find_matches(query, budget, db_path=None):
    """Recipes that pass the threshold, best first. An empty list means a no-match."""
    db_path = db_path or recipe_search.DB_PATH
    calories = query["Calories"]
    ranges = {"calories": (calories["min"], calories["max"]) if calories.get("explicit")
              else _around(budget["calories"], CALORIE_TOLERANCE)}
    for key in _checked_macros(budget, query):
        ranges[MACRO_ARGUMENTS[key]] = _around(budget[key], MACRO_TOLERANCE)
    found = recipe_search.find_recipes(limit=POOL_SIZE, db_path=db_path, **_find_args(query), **ranges)
    matches = [recipe for recipe in found.to_dict("records") if passes_threshold(recipe, budget, query)]
    matches.sort(key=lambda recipe: fit_score(recipe, query))
    return matches


def search(query, budget, db_path=None):
    """Matches first, then the closest other recipes. Returns (recipes, widened, number of matches)."""
    matches = find_matches(query, budget, db_path)
    others, widened = run_query(query, db_path)
    match_ids = {recipe["RecipeId"] for recipe in matches}
    others = [recipe for recipe in others if recipe["RecipeId"] not in match_ids]
    return (matches + others)[:MAX_RESULTS], widened and not matches, len(matches)


def build_query(filters, budget, profile=None):
    """The search as JSON, keyed by the recipe database's own column names.

    `filters` comes from preference_parser.parse_preferences. This is what the
    page shows, and run_query reads only this, so the two cannot drift apart.
    """
    profile = profile or {}
    search_args = preference_parser.to_search_args(filters)

    # the user's saved allergens and diets always apply, plus what they typed
    allergens = [a for a in profile.get("allergens", []) if isinstance(a, str) and a.strip()]
    known = [a for a in allergens if a in recipe_search.ALLERGEN_WORDS]
    typed_words = [a.strip().lower() for a in allergens if a not in recipe_search.ALLERGEN_WORDS]
    diets = list(dict.fromkeys(list(profile.get("diets", [])) + search_args["diets"]))
    diets = [diet for diet in diets if diet in preference_parser.DIETS]
    skill = search_args.get("skill", profile.get("cooking_skill"))
    if skill not in recipe_search.SKILL_LEVELS:
        skill = "Advanced"

    query = {}
    for diet in diets:
        query[diet] = 1
    for allergen in known:
        query[recipe_search.free_column(allergen)] = 1
    if filters["cuisines"]:
        # any one of these, found in Keywords, RecipeCategory or Name
        query["Keywords|RecipeCategory|Name"] = [c.title() for c in filters["cuisines"]]
    if "max_cook_minutes" in search_args:
        query["CookTime"] = {"max_minutes": search_args["max_cook_minutes"]}
    macro_preferences = {key: True for key in preference_parser.MACRO_PREFERENCES if key in search_args}
    if macro_preferences:
        query["macro_preferences"] = macro_preferences
    exclusions = list(dict.fromkeys(typed_words + search_args["allergens"]))
    if exclusions:
        query["exclude_words"] = {"columns": EXCLUSION_COLUMNS, "words": exclusions}
    query["SkillLevel"] = {"max": recipe_search.SKILL_LEVELS.index(skill) + 1}
    requested_calories = filters.get("calories")
    target = budget["calories"] if requested_calories is None else requested_calories
    query["Calories"] = _target_range(target, preference_parser.NUMERIC_TOLERANCE)
    if requested_calories is not None:
        query["Calories"]["explicit"] = True
    for key, column in MACRO_COLUMNS.items():
        if filters.get(key) is not None:
            query[column] = _target_range(filters[key], MACRO_TOLERANCE)
    # flavours and cooking styles have no column, so they only push matching names up the list
    boost = filters["flavors"] + filters["preparation"]
    if boost:
        query["rank_boost_words"] = boost
    return query


def _target_range(target, tolerance):
    margin = target * tolerance
    return {"min": target - margin, "max": target + margin, "target": target}


def generation_budget(budget, query):
    """Use explicit nutrition targets when generating and verifying a recipe."""
    macros = {key: query[column]["target"] for key, column in MACRO_COLUMNS.items() if column in query}
    if query["Calories"].get("explicit") or macros:
        return {"calories": query["Calories"]["target"], **macros}
    return budget


def generated_target_misses(recipe, query):
    """Describe which requested nutrition targets the USDA totals missed."""
    calories = recipe["Calories"]
    target = query["Calories"]
    tolerance = preference_parser.NUMERIC_TOLERANCE if target.get("explicit") else CALORIE_TOLERANCE
    low, high = _around(target["target"], tolerance)
    misses = []
    if not low <= calories <= high:
        misses.append(f"{calories:g} kcal instead of about {target['target']:g} kcal")
    for key, column in MACRO_COLUMNS.items():
        if column in query and not query[column]["min"] <= recipe[column] <= query[column]["max"]:
            nutrient = MACRO_ARGUMENTS[key]
            misses.append(f"{recipe[column]:g} g {nutrient} instead of about {query[column]['target']:g} g")

    preferences = query.get("macro_preferences", {})
    if preferences.get("high_protein") and recipe["ProteinContent"] * 400 < calories * 30:
        misses.append("protein provided less than 30% of calories")
    if preferences.get("low_carb") and recipe["CarbohydrateContent"] * 400 >= calories * 26:
        misses.append("carbohydrates provided 26% or more of calories")
    if preferences.get("low_fat") and recipe["FatContent"] * 900 > calories * 30:
        misses.append("fat provided more than 30% of calories")
    return misses


def _find_args(query):
    diets = [diet for diet in preference_parser.DIETS if query.get(diet) == 1]
    allergens = [
        allergen for allergen in recipe_search.ALLERGEN_WORDS
        if query.get(recipe_search.free_column(allergen)) == 1
    ]
    allergens += query.get("exclude_words", {}).get("words", [])
    skill = recipe_search.SKILL_LEVELS[query["SkillLevel"]["max"] - 1]
    return {
        "diets": diets,
        "allergens": allergens,
        "cuisines": query.get("Keywords|RecipeCategory|Name", []),
        "skill": skill,
        "near_calories": query["Calories"]["target"],
        "max_cook_minutes": query.get("CookTime", {}).get("max_minutes"),
        **{
            MACRO_ARGUMENTS[key]: (query[column]["min"], query[column]["max"])
            for key, column in MACRO_COLUMNS.items() if column in query
        },
        **query.get("macro_preferences", {}),
    }


def fit_score(recipe, query):
    """Rank by nutrition fit and requested flavour or preparation matches."""
    target = max(query["Calories"]["target"], 1)
    score = abs(recipe["Calories"] - target) / target
    for column in MACRO_COLUMNS.values():
        if column in query:
            target = query[column]["target"]
            score += abs(recipe[column] - target) / max(target, 1)
    name = str(recipe.get("Name", "")).lower()
    for word in query.get("rank_boost_words", []):
        if word in name:
            score -= 0.15
    return score


def run_query(query, db_path=None):
    """Search the database and return (recipes ranked best first, whether the calorie range was widened)."""
    db_path = db_path or recipe_search.DB_PATH
    args = _find_args(query)
    calorie_range = (query["Calories"]["min"], query["Calories"]["max"])
    strict = recipe_search.find_recipes(calories=calorie_range, limit=POOL_SIZE, db_path=db_path, **args)
    recipes = strict.to_dict("records")
    recipes.sort(key=lambda recipe: fit_score(recipe, query))
    if len(recipes) >= RESULTS_SHOWN or query["Calories"].get("explicit"):
        return recipes[:MAX_RESULTS], False

    target = query["Calories"]["target"]
    calories = tuple(round(target * share) for share in FALLBACK_CALORIE_RANGE)
    pool = recipe_search.find_recipes(calories=calories, limit=POOL_SIZE, db_path=db_path, **args)
    if len(pool) < RESULTS_SHOWN:
        pool = recipe_search.find_recipes(limit=POOL_SIZE, db_path=db_path, **args)
    strict_ids = set(strict["RecipeId"])
    fallback = [recipe for recipe in pool.to_dict("records") if recipe["RecipeId"] not in strict_ids]
    fallback.sort(key=lambda recipe: fit_score(recipe, query))
    return (recipes + fallback)[:MAX_RESULTS], bool(fallback)


def log_request(slot, craving, matches):
    """Write down one recipe request and whether the dataset or the AI answered it."""
    answer = f"matched from the dataset ({matches} matches)" if matches else "no match, sent to the AI generator"
    request_log.info("Recipe request for %s, craving %r: %s", slot, craving, answer)


def fit_label(recipe, query):
    """Short text for how a recipe's calories compare with the slot budget."""
    target = query["Calories"]["target"]
    difference = recipe["Calories"] - target
    if abs(difference) <= target * preference_parser.NUMERIC_TOLERANCE:
        return "On budget"
    gap = round(difference)
    return f"{abs(gap):,} kcal {'over' if gap > 0 else 'under'}"


def database_ready(db_path=None):
    return (db_path or recipe_search.DB_PATH).exists()
