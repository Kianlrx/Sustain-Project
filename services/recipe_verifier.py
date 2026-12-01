# Checks an AI recipe's nutrition against USDA FoodData Central (SCRUM-20).
# Each ingredient is matched to a USDA food, its nutrition is added up by weight,
# and the total is compared with the meal's calorie budget.

import csv
import logging
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, ROUND_HALF_UP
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
LOOKUP_TIMEOUT_SECONDS = 5
MATCH_TIMEOUT_SECONDS = 10
MAX_KCAL_PER_GRAM = 9
# everyday USDA foods bundled with the app, because USDA's search ranks some of them badly ("milk" finds crackers first)
COMMON_FOODS = Path(__file__).resolve().parents[1] / "assets" / "common_usda_foods.csv"
PLAIN_WATER_WORDS = {
    "water", "ice", "cube", "tap", "filtered", "drinking", "bottled", "still", "plain", "distilled",
    "mineral", "spring", "sparkling", "carbonated", "boiling", "boiled", "hot", "warm", "cold", "chilled",
    "room", "temperature", "for", "cooking", "crushed",
}
PLAIN_SALT_WORDS = {
    "salt", "table", "sea", "kosher", "iodized", "iodised", "non", "pink", "himalayan", "fine", "coarse", "flake", "plain",
}
PREP_WORDS = {
    "fresh", "chopped", "minced", "diced", "sliced", "finely", "roughly", "peeled", "crushed", "ground",
    "grated", "shredded", "large", "medium", "small", "cut", "piece", "optional", "taste", "garnish", "drained",
    "cubed", "pitted", "halved", "rinsed", "trimmed", "into", "and",
}
UNCOOKED_WORDS = {"dry", "dried", "raw", "uncooked"}
COOKED_WORDS = {"cooked", "boiled", "steamed", "baked", "roasted", "fried", "grilled"}
HANDLING_WORDS = {"chopped", "minced", "diced", "sliced", "finely", "roughly", "peeled", "crushed", "grated", "shredded"}
DISTINCT_FORMS = {"canned", "tinned", "frozen", "dried", "smoked", "pickled", "dehydrated"}
SEASONING = re.compile(
    r"\b(?:oil|salt|spices?|turmeric|cumin|paprika|peppercorns?|(?:black|white) pepper|chill?i (?:powder|flakes?)|"
    r"garlic|ginger|cinnamon|masala|lemon juice|vinegar|coriander|onion powder|cayenne|cardamom|nutmeg|"
    r"cloves?|allspice|fenugreek|oregano|thyme|rosemary|basil|parsley|cilantro|dill|mint|bay (?:leaf|leaves)|"
    r"soy sauce|tamari|fish sauce|worcestershire)\b", re.I,
)
FIXED_QUANTITY = re.compile(rf"{SEASONING.pattern}|\bwater\b", re.I)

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
    wanted = _words(name) - PREP_WORDS - UNCOOKED_WORDS - COOKED_WORDS - {"spice"}
    return len(wanted & _words(description)) / max(len(wanted), 1)


def _preparation(text):
    states = set()
    words = _words(re.sub(r"\bdry[- ]roasted\b", "roasted", text, flags=re.IGNORECASE))
    if words & UNCOOKED_WORDS:
        states.add("uncooked")
    if words & COOKED_WORDS:
        states.add("cooked")
    return states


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
    options = []
    for order, food in enumerate(foods, first_order):
        food_id = str(food["fdcId"])
        description = food.get("description", "")
        score = match_score(name, description)
        if food_id in usda.BLOCKED_FDC_IDS or score <= 0:
            continue
        nutrients = _per_100g(food)
        if nutrients["calories"] > MAX_KCAL_PER_GRAM * 100:
            continue
        options.append({
            "fdc_id": food_id, "description": description, "score": score, "order": order, "per_100g": nutrients,
        })
    return options


@lru_cache(maxsize=1)
def _common_foods():
    with COMMON_FOODS.open(encoding="utf-8") as file:
        return [
            {"fdcId": row["fdc_id"], "description": row["name"],
             "per_100g": {key: float(row[key]) for key in NUTRIENTS}}
            for row in csv.DictReader(file)
        ]


@lru_cache(maxsize=512)
def find_options(name, preparation=None):
    """USDA foods that might be this ingredient, closest first (SCRUM-35)."""
    states = _preparation(name)
    if len(states) > 1:
        return ()
    preparation = preparation or next(iter(states), None)
    common = [
        {"fdc_id": str(food["fdcId"]), "description": food["description"], "score": score,
         "order": -100 + order, "per_100g": food["per_100g"]}
        for order, food in enumerate(_common_foods())
        if (score := match_score(name, food["description"])) > 0
    ]
    options = common + _closest(name, usda.search_raw_foods(name, page_size=25, timeout=LOOKUP_TIMEOUT_SECONDS, data_types=CORE_TYPES))
    if preparation:
        options = [option for option in options if _preparation(option["description"]) == {preparation}]
    if not options or max(option["score"] for option in options) < MIN_MATCH:
        # USDA's lab data has nothing close, so look at every food type, branded ones too
        additional = _closest(name, usda.search_raw_foods(name, page_size=25, timeout=LOOKUP_TIMEOUT_SECONDS), first_order=100)
        options += [
            option for option in additional
            if not preparation or _preparation(option["description"]) == {preparation}
        ]
    # the same food can come back from both searches
    unique = {option["fdc_id"]: option for option in options}
    return tuple(sorted(unique.values(), key=lambda option: _rank(name, option))[:MAX_OPTIONS])


def _salt_or_water(part):
    words = _words(part)
    if words & {"water", "ice"} and words <= PLAIN_WATER_WORDS:
        return "Plain ice (built-in)" if "ice" in words and "water" not in words else "Plain water (built-in)"
    if "salt" in words and words <= PLAIN_SALT_WORDS:
        return "Plain salt (built-in)"
    return None


def _options_for(part, name, states):
    if description := _salt_or_water(part):
        return {"description": description, "per_100g": dict.fromkeys(NUTRIENTS, 0.0)}
    if len(states) > 1:
        return ()
    preparation = next(iter(states), None)
    words = _words(name)
    # Match common single spices even if the USDA hint omits the category or cut.
    pantry_words = _words(part) - {"ground", "plain", "spice"}
    if pantry_words == {"chilli", "powder"}:
        pantry_words = {"chili", "powder"}
    if pantry_words == {"cumin"}:
        pantry_words = {"cumin", "seed"}
    if words >= {"olive", "oil"} and words <= {"extra", "virgin", "olive", "oil"}:
        words = {"olive", "oil"}
    for food in _common_foods():
        food_words = _words(food["description"])
        pantry_match = "spice" in food_words and pantry_words == food_words - {"spice", "ground"}
        if (words == food_words or pantry_match) and (not preparation or _preparation(food["description"]) == {preparation}):
            return food
    try:
        options = tuple(
            option for option in find_options(name, preparation) if not _salt_or_water(option["description"])
        )
        exact = [option for option in options if words == _words(option["description"])]
        return exact[0] if len(exact) == 1 else options
    except (usda.USDAError, ValueError):
        return None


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
        answer = preference_parser.ask_model(
            MATCH_PROMPT, prompt, "usda_matches", MATCH_SCHEMA, MATCH_TIMEOUT_SECONDS, 1024, attempts=1,
        )["choices"]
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
    """Match USDA foods, adjust the portion, and return the final amounts and nutrition."""
    names = recipe["IngredientUSDANames"]
    grams = recipe["IngredientGrams"]
    parts = recipe["RecipeIngredientParts"]
    quantities = recipe.get("RecipeIngredientQuantities", [""] * len(parts))
    preparations = [
        _preparation(f"{part} {name} {quantity}")
        for part, name, quantity in zip(parts, names, quantities)
    ]
    # A generated USDA hint cannot turn a different ingredient into plain water or salt.
    lookup_names = [part if _salt_or_water(name) else name for part, name in zip(parts, names, strict=True)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        options = list(pool.map(_options_for, parts, lookup_names, preparations))

    picks = pick_matches(lookup_names, [choices if isinstance(choices, tuple) else () for choices in options])
    checks = []
    for choices, picked, weight in zip(options, picks, grams):
        food = choices if isinstance(choices, dict) else picked
        if food:
            # scale the per-100 g values to the ingredient's weight
            checks.append({"food": food["description"], "nutrients": {k: food["per_100g"][k] * weight / 100 for k in NUTRIENTS}})
        else:
            checks.append(None)

    rows = [
        {"ingredient": part, "grams": weight,
         "usda_food": check["food"] if check else ("Conflicting preparation" if len(states) > 1 else "No match"),
         "calories": check["nutrients"]["calories"] if check else None,
         "nutrients": check["nutrients"] if check else None}
        for part, weight, check, states in zip(parts, grams, checks, preparations)
    ]
    unmatched = [part for part, check in zip(recipe["RecipeIngredientParts"], checks) if check is None]
    if unmatched:
        # an ingredient USDA can't check means the total can't be trusted (SCRUM-118)
        reason = "USDA could not be reached for" if None in options else "No USDA match for"
        recipe, rows = _finalize_ingredients(recipe, rows, preparations)
        return _with_result(recipe, "unverified", rows=rows,
                            reason=f"{reason} {', '.join(unmatched)}, so this uses the AI's estimate.")

    # add up every ingredient's USDA nutrition (SCRUM-36)
    original_calories = sum(row["calories"] for row in rows)
    target = budget["calories"]
    fixed_calories = sum(row["calories"] for row in rows if FIXED_QUANTITY.search(row["ingredient"]))
    adjustable_calories = original_calories - fixed_calories
    portion = (target - fixed_calories) / adjustable_calories if adjustable_calories > 0 else 0
    tolerance = target * CALORIE_TOLERANCE
    if abs(original_calories - target) <= tolerance or not PORTION_RANGE[0] <= portion <= PORTION_RANGE[1]:
        portion = 1.0

    recipe, rows = _finalize_ingredients(recipe, rows, preparations, portion)
    totals = {key: sum(row["nutrients"][key] for row in rows) for key in NUTRIENTS}
    if abs(totals["calories"] - target) > tolerance:
        status, reason = "flagged", f"USDA puts this at {round(totals['calories']):,} kcal, too far from the {target:,} kcal budget."
    elif portion != 1.0:
        status = "adjusted"
        reason = (f"The original amounts came to {round(original_calories):,} kcal. "
                  "The main ingredient amounts shown have been adjusted to fit this meal.")
    else:
        status, reason = "verified", "USDA calories are within 10% of this meal's budget."
    return _with_result(recipe, status, rows=rows, reason=reason, totals=totals)


def _finalize_ingredients(recipe, rows, preparations, portion=1.0):
    """Combine repeated ingredients and use their displayed weights for USDA and diary totals."""
    groups = {}
    for index, (row, states) in enumerate(zip(rows, preparations, strict=True)):
        name = unicodedata.normalize("NFKD", row["ingredient"].casefold())
        name = "".join(char for char in name if not unicodedata.combining(char))
        words = re.findall(r"\d+(?:\.\d+)?%?|[^\W\d_]+", name)
        forms = _words(recipe["IngredientUSDANames"][index]) & DISTINCT_FORMS
        key = (tuple(word for word in words if word not in HANDLING_WORDS), frozenset(states | forms))
        if not row["grams"] or not key[0]:
            key = index
        groups.setdefault(key, []).append(index)

    columns = ("RecipeIngredientParts", "RecipeIngredientQuantities", "IngredientGrams", "IngredientUSDANames")
    original_quantities = recipe.get("RecipeIngredientQuantities", [""] * len(rows))
    finalized = {**recipe, **{column: [] for column in columns}}
    final_rows = []
    scale = Decimal(str(portion))
    for indices in groups.values():
        first = indices[0]
        items = [rows[index] for index in indices]
        part = items[0]["ingredient"]
        weight = sum(Decimal(str(item["grams"])) for item in items)
        grams = float(weight)
        if weight and not SEASONING.search(part):
            scaled = weight if FIXED_QUANTITY.search(part) else weight * scale
            grams = max(1, int(scaled.to_integral_value(rounding=ROUND_HALF_UP)))
        quantity = f"{Decimal(str(grams)).normalize():f} g" if grams else original_quantities[first]
        factor = grams / float(weight) if weight else 1.0
        nutrients = None
        if all(item["nutrients"] is not None for item in items):
            nutrients = {key: sum(item["nutrients"][key] for item in items) * factor for key in NUTRIENTS}
        for column, value in zip(columns, (part, quantity, grams, recipe[columns[3]][first])):
            finalized[column].append(value)
        final_rows.append({
            "ingredient": part, "grams": grams,
            "usda_food": " / ".join(dict.fromkeys(item["usda_food"] for item in items)),
            "calories": nutrients["calories"] if nutrients is not None else None,
            "nutrients": nutrients,
        })
    return finalized, final_rows


def diary_ingredients(recipe):
    """Return individual diary entries and any ingredients missing nutrition."""
    check = recipe.get("Verification") or {}
    rows = check.get("ingredients", [])
    portion = check.get("portion", 1.0)
    ingredients = list(zip(
        recipe["RecipeIngredientParts"], recipe["RecipeIngredientQuantities"], recipe["IngredientGrams"],
        strict=True,
    ))
    nutrients = [row.get("nutrients") for row in rows] if len(rows) == len(ingredients) else [None] * len(ingredients)
    # Older recipes can still contain a USDA match for ingredients handled locally today.
    nutrients = [dict.fromkeys(NUTRIENTS, 0.0) if _salt_or_water(name) else values
                 for (name, _, _), values in zip(ingredients, nutrients, strict=True)]
    missing = [
        name for (name, _, grams), values in zip(ingredients, nutrients, strict=True)
        if values is None or (grams and values["calories"] > MAX_KCAL_PER_GRAM * grams + 1e-6)
    ]
    if missing:
        return [], missing

    entries = []
    for (name, amount, grams), values in zip(ingredients, nutrients):
        entries.append({
            "food_name": name if grams else f"{name} ({amount})",
            "quantity": grams * portion if grams else 1,
            "quantity_unit": "g" if grams else "recipe portion",
            **{key: round(values[key] * portion) for key in NUTRIENTS},
        })
    return entries, []


def _with_result(recipe, status, rows=(), reason="", totals=None):
    recipe = dict(recipe)
    recipe["Verification"] = {
        "status": status,
        "label": STATUS_TEXT[status],
        "reason": reason,
        "portion": 1.0,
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
