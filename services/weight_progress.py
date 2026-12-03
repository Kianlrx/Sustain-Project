# Checks the average weight trend against the expected rate of change, and gives advice:
# on track, losing too slowly (tips from the food logs) or losing too fast (eat a bit more).

import json
import logging
from collections import defaultdict
from datetime import date, timedelta
from functools import lru_cache

from services import preference_parser
from services.preference_parser import AIServiceError

TREND_WINDOW_DAYS = 28  # the trend is measured over the last 4 weeks of weigh-ins
MIN_WEIGH_INS = 3
MIN_SPAN_DAYS = 10  # weigh-ins closer together than this are mostly water and noise
# within half the expected rate (at least 0.1 kg a week) counts as on track
TOLERANCE_SHARE = 0.5
MIN_TOLERANCE_KG_PER_WEEK = 0.1
MAX_SAFE_LOSS_SHARE = 0.01  # losing over 1% of body weight a week is too fast
KCAL_PER_KG = 7700  # energy in 1 kg of body weight
EXTRA_KCAL_RANGE = (100, 300)  # how much more to eat when losing too fast
FOOD_DAYS = 14  # days of food logs looked at for tips
SNACK_SHARE = 0.15  # snacks above this share of calories get a tip
UNDER_EATING_KCAL = 200  # eating this far under target means the diet isn't being followed
MAX_TIPS = 3

STATUS_BADGES = {
    "on_track": ("On track", "green"),
    "behind": ("Behind plan", "orange"),
    "ahead": ("Ahead of plan", "blue"),
    "not_enough_data": ("Not enough data yet", "gray"),
}

TIPS_PROMPT = """You are a friendly nutrition coach in a food diary app.
The person's weight trend is behind their plan, for example they are losing weight slower than expected.
Using only their food log summary, give 2 or 3 short, specific tips that name their actual foods and meals,
e.g. "Cut the cookies you log as a snack on most days, they add about 300 kcal".
Never invent foods that are not in the summary, and only use calorie numbers from the summary.
Each tip is one sentence. Do not work out percentages. No medical claims."""
TIPS_SCHEMA = {
    "type": "object",
    "properties": {"tips": {"type": "array", "items": {"type": "string"}}},
    "required": ["tips"],
    "additionalProperties": False,
}

logger = logging.getLogger(__name__)


def weekly_rate(points):
    """Slope of a straight line through (date, kg) points, in kg per week."""
    days = [day.toordinal() for day, _ in points]
    weights = [kg for _, kg in points]
    mean_day = sum(days) / len(days)
    mean_kg = sum(weights) / len(weights)
    spread = sum((day - mean_day) ** 2 for day in days)
    if spread == 0:
        return 0.0
    slope = sum((day - mean_day) * (kg - mean_kg) for day, kg in zip(days, weights)) / spread
    return slope * 7


def check_progress(entries, trend, expected_by_date):
    """Compare the trend's rate over the last 4 weeks with the expected rate over the same days."""
    if not entries:
        return {"status": "not_enough_data", "weigh_ins": 0, "days": 0}
    latest = date.fromisoformat(entries[-1]["log_date"])
    start = latest - timedelta(days=TREND_WINDOW_DAYS)
    # the trend line's value on each weigh-in day in the window
    points = [
        (date.fromisoformat(entry["log_date"]), kg)
        for entry, kg in zip(entries, trend)
        if date.fromisoformat(entry["log_date"]) >= start
    ]
    span = (points[-1][0] - points[0][0]).days
    result = {"weigh_ins": len(points), "days": span}
    if len(points) < MIN_WEIGH_INS or span < MIN_SPAN_DAYS:
        return {**result, "status": "not_enough_data"}

    actual = weekly_rate(points)
    first, last = points[0][0].isoformat(), points[-1][0].isoformat()
    expected = (expected_by_date[last] - expected_by_date[first]) / span * 7
    # positive gap means heavier than the plan's pace, e.g. losing too slowly
    gap = actual - expected
    tolerance = max(MIN_TOLERANCE_KG_PER_WEEK, TOLERANCE_SHARE * abs(expected))
    too_fast_loss = max(0.0, -actual - MAX_SAFE_LOSS_SHARE * entries[-1]["weight_kg"])
    # the plan expects a loss but the trend isn't going down
    stalled = expected < -0.05 and actual >= 0
    if gap > tolerance or stalled:
        status = "behind"
    elif gap < -tolerance or too_fast_loss > 0:
        status = "ahead"
    else:
        status = "on_track"
    result.update(status=status, actual_kg_per_week=actual, expected_kg_per_week=expected)
    if status == "ahead":
        result["extra_kcal"] = extra_calories(max(-gap, too_fast_loss))
    return result


def extra_calories(kg_per_week):
    """Calories a day that would slow the change down by kg_per_week, rounded to 50 and kept small."""
    kcal = round(kg_per_week * KCAL_PER_KG / 7 / 50) * 50
    low, high = EXTRA_KCAL_RANGE
    return min(high, max(low, kcal))


def describe_rate(kg_per_week, unit="kg", factor=1.0):
    """Words for a rate, e.g. "losing 0.5 kg a week"."""
    amount = abs(kg_per_week) * factor
    if amount < 0.05:
        return "holding steady"
    return f"{'losing' if kg_per_week < 0 else 'gaining'} {amount:.1f} {unit} a week"


def headline(progress, unit="kg", factor=1.0):
    """One or two sentences that sum up the check."""
    if progress["status"] == "not_enough_data":
        return (f"Log your weight at least {MIN_WEIGH_INS} times over {MIN_SPAN_DAYS} days "
                "to see how you're doing against your plan.")
    actual = describe_rate(progress["actual_kg_per_week"], unit, factor)
    expected = describe_rate(progress["expected_kg_per_week"], unit, factor)
    if progress["status"] == "on_track":
        return f"You're doing good! Your trend is {actual}, in line with your plan ({expected}). Keep it up."
    if progress["status"] == "behind":
        return f"Your trend is {actual}, but your plan expects {expected}. Here's what your food log shows."
    return (f"Your trend is {actual}, faster than your plan ({expected}). Losing this fast usually means "
            f"you're not following your diet and eating too little. Try eating about "
            f"{progress['extra_kcal']} kcal more a day so you keep your energy and muscle.")


def summarize_food(entries, calorie_target, days=FOOD_DAYS):
    """The numbers the tips are based on: daily average, snacks and the biggest foods."""
    logged_days = sorted({entry["log_date"] for entry in entries})
    if not entries:
        return {"logged_days": 0, "days": days, "calorie_target": calorie_target}
    total = sum(entry["calories"] for entry in entries)
    per_day = defaultdict(int)
    for entry in entries:
        per_day[entry["log_date"]] += entry["calories"]
    foods = defaultdict(lambda: {"calories": 0, "times": 0, "meals": set()})
    for entry in entries:
        food = foods[entry["food_name"].strip().lower()]
        food["calories"] += entry["calories"]
        food["times"] += 1
        food["meals"].add(entry["meal_slot"])
    top = sorted(foods.items(), key=lambda item: -item[1]["calories"])[:5]
    snacks = [entry for entry in entries if entry["meal_slot"] == "Snack"]
    snack_foods = defaultdict(int)
    for entry in snacks:
        snack_foods[entry["food_name"].strip().lower()] += entry["calories"]
    return {
        "logged_days": len(logged_days),
        "days": days,
        "calorie_target": calorie_target,
        "average_kcal": round(total / len(logged_days)),
        "days_over_target": sum(1 for kcal in per_day.values() if kcal > calorie_target),
        "snack_kcal_per_day": round(sum(entry["calories"] for entry in snacks) / len(logged_days)),
        "snack_share": round(sum(entry["calories"] for entry in snacks) / total, 2) if total else 0,
        "top_snacks": [name for name, _ in sorted(snack_foods.items(), key=lambda item: -item[1])[:3]],
        "top_foods": [
            {"food": name, "calories": data["calories"], "times": data["times"], "meals": sorted(data["meals"])}
            for name, data in top
        ],
    }


def under_eating_note(summary):
    """A sentence about eating well under target, from the food log, or None."""
    if not summary["logged_days"]:
        return None
    under = summary["calorie_target"] - summary["average_kcal"]
    if under < UNDER_EATING_KCAL:
        return None
    return (f"Your food log shows about {summary['average_kcal']:,} kcal a day, {under:,} under your "
            f"{summary['calorie_target']:,} kcal target.")


def rule_tips(summary):
    """Tips worked out from the numbers alone, used when the AI isn't available."""
    if not summary["logged_days"]:
        return ["Log what you eat for a few days so we can see what's slowing your progress."]
    tips = []
    over = summary["average_kcal"] - summary["calorie_target"]
    if over > 0:
        tips.append(f"You average {summary['average_kcal']:,} kcal a day, {over:,} over your "
                    f"{summary['calorie_target']:,} kcal target, on {summary['days_over_target']} of "
                    f"{summary['logged_days']} logged days.")
    if summary["snack_share"] >= SNACK_SHARE and summary["top_snacks"]:
        tips.append(f"Snacks add about {summary['snack_kcal_per_day']:,} kcal a day, mostly "
                    f"{', '.join(summary['top_snacks'])}. Swapping some for fruit or yogurt would help.")
    if summary["top_foods"]:
        food = summary["top_foods"][0]
        tips.append(f"{food['food'].capitalize()} is your biggest source of calories "
                    f"({food['calories']:,} kcal over {food['times']} logs). A smaller portion would add up.")
    if over <= 0:
        tips.append("Your logs are within target, so check that everything is logged, "
                    "including drinks, cooking oil and sauces.")
    return tips[:MAX_TIPS]


@lru_cache(maxsize=128)
def _ai_tips(summary_json):
    # the same summary gives the same tips, so each one only asks the AI once
    answer = preference_parser.ask_model(TIPS_PROMPT, summary_json, "weight_tips", TIPS_SCHEMA, 30, 1024)
    tips = [tip.strip() for tip in answer.get("tips", []) if isinstance(tip, str) and tip.strip()]
    if not tips:
        raise AIServiceError("AI gave no tips.")
    return tuple(tip[:240] for tip in tips[:MAX_TIPS])


def food_tips(summary):
    """Tips for someone behind their plan. Returns (tips, whether the AI wrote them)."""
    if not summary["logged_days"] or not preference_parser.get_api_key():
        return rule_tips(summary), False
    try:
        return list(_ai_tips(json.dumps(summary, sort_keys=True))), True
    except (AIServiceError, KeyError, TypeError, AttributeError) as error:
        logger.warning("Using rule-based weight tips: %s", error)
        return rule_tips(summary), False
