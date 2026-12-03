# Find a Recipe page (SCRUM-77). Opened from the chef hat button above the meals
# and from "+ Add > Find a recipe" on a meal. The user describes what they feel
# like, picks a meal slot, and gets the recipes that best fit that slot's budget.
from html import escape
from pathlib import Path

import streamlit as st

from services import db, preference_parser, recipe_finder, recipe_generator, recipe_search, recipe_verifier

STATE_KEY = "recipe_finder"

PAGE_STYLES = """
<style>
    .block-container:has(.st-key-finder_back) {
        padding-top: 4.75rem;
    }
    .st-key-finder_budget {
        padding: 8px 14px;
        border: 1px solid var(--sustain-border);
        border-radius: 10px;
        background: var(--sustain-surface);
        color: var(--sustain-secondary);
        font-size: .8125rem;
        font-variant-numeric: tabular-nums;
    }
    .st-key-finder_recipe_saved button,
    .st-key-finder_recipe_saved button:is(:hover, :active, :focus) {
        background-color: #352027;
        border-color: #59303B;
        color: #FF5878;
    }
    .st-key-finder_recipe_saved button:hover {
        background-color: #422831;
    }
    .finder-budget strong { color: var(--sustain-text); font-weight: 500; }
    [class*="st-key-finder_result_"], .st-key-finder_generated {
        padding: 12px 16px;
        border: 1px solid var(--sustain-border);
        border-radius: 12px;
        background: var(--sustain-surface);
    }
    .finder-result-name { color: var(--sustain-text); font-weight: 500; line-height: 1.3; }
    .finder-result-meta {
        margin-top: 4px;
        color: var(--sustain-muted);
        font-size: .8125rem;
        font-variant-numeric: tabular-nums;
    }
    .finder-fit {
        color: var(--sustain-accent);
        font-size: .8125rem;
        font-weight: 500;
        white-space: nowrap;
    }
    .finder-recipe-details {
        display: grid;
        grid-template-columns: minmax(0, 1fr) minmax(0, 2fr);
        gap: 1rem;
        overflow-wrap: anywhere;
    }
    .finder-recipe-details h4 {
        margin: 0 0 .5rem;
        padding: 0;
        font-size: 1rem;
    }
    .finder-recipe-details li + li { margin-top: .5rem; }
    .finder-recipe-instructions {
        border-inline-start: 1px solid var(--sustain-border);
        padding-inline-start: 1rem;
    }
    @media (max-width: 600px) {
        .finder-recipe-details { grid-template-columns: minmax(0, 1fr); }
        .finder-recipe-instructions {
            border-inline-start: 0;
            border-block-start: 1px solid var(--sustain-border);
            padding: 1rem 0 0;
        }
    }
</style>
"""


def _state():
    state = st.session_state.get(STATE_KEY)
    if state is None:
        state = {"split": dict(recipe_finder.DEFAULT_SPLIT)}
        st.session_state[STATE_KEY] = state
    return state


def render_find_recipe_page(request):
    state = _state()
    state.setdefault("slot", request["slot"])
    targets = request["targets"]
    user = st.session_state.user

    st.html(PAGE_STYLES)
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        if st.button("Back to diary", key="finder_back", icon=":material/arrow_back:"):
            st.session_state.pop("meal_request", None)
            st.session_state.pop(STATE_KEY, None)
            st.rerun()
    st.title("Find a recipe", anchor=False)

    remaining = request["remaining"]
    with st.container(key="finder_budget"):
        st.html(
            '<div class="finder-budget">Left today: '
            f'<strong>{remaining["calories"]:,} kcal</strong> · '
            f'P {remaining["protein_g"]}g · C {remaining["carbs_g"]}g · F {remaining["fat_g"]}g</div>'
        )

    submission = _search_form(
        key="recipe_search_form",
        data={
            "craving": state.get("craving", ""),
            "slot": state["slot"],
            "split": state["split"],
            "calories": targets["calories"],
            "maxLength": preference_parser.MAX_PROMPT_LENGTH,
        },
        on_search_change=lambda: None,
    ).search
    if submission is not None:
        _submit_search(submission, state, targets, user)

    _render_generated(state, user, request["log_date"])
    _render_results(state, user, request["log_date"])

    # shown under the matches so the user can ask for their own recipe if they don't like any of them (SCRUM-84)
    if "results" in state:
        st.divider()
        if st.button("Generate Custom AI Recipe", key="finder_generate", icon=":material/auto_awesome:"):
            _generate(state)
            st.rerun()

MIC_ICON = (
    '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2" width="6" height="12" rx="3"/>'
    '<path d="M19 10v1a7 7 0 0 1-14 0v-1"/><line x1="12" y1="18" x2="12" y2="22"/></svg>'
)

def _search_html():
    rows = "".join(
        f'<div class="slot" data-slot="{slot}">'
        f'<label><input type="radio" name="meal" value="{slot}" required> '
        f'{"Snacks" if slot == "Snack" else slot}</label>'
        f'<button type="button" data-change="-{recipe_finder.SPLIT_STEP}" aria-label="Decrease calorie share for {slot.lower()}">&minus;</button>'
        '<output class="share"></output>'
        f'<button type="button" data-change="{recipe_finder.SPLIT_STEP}" aria-label="Increase calorie share for {slot.lower()}">+</button>'
        '<output class="budget"></output></div>'
        for slot in recipe_finder.MEAL_SLOTS
    )
    return f"""
        <form>
            <label>What do you feel like?
                <textarea name="craving" placeholder="e.g. Indian food with 60 g of protein and 300 kcal, ready in under 30 minutes"></textarea>
            </label>
            <button type="button" class="voice" hidden title="Uses your browser's speech recognition">{MIC_ICON}Speak instead</button>
            <small class="voice-status" role="status" hidden></small>
            <fieldset><legend>Which meal is it for?</legend>{rows}</fieldset>
            <small class="total" hidden></small>
            <button type="submit">Find recipes</button>
        </form>
    """


_PATH = Path(__file__).resolve().parents[1] / "components" / "recipe_finder"
_search_form = st.components.v2.component(
    "sustain_recipe_search",
    html=_search_html(),
    css=(_PATH / "search.css").read_text(encoding="utf-8"),
    js=(_PATH / "search.js").read_text(encoding="utf-8"),
)


def _submit_search(submission, state, targets, user):
    if not isinstance(submission, dict):
        return
    craving = submission.get("craving")
    slot = submission.get("slot")
    split = submission.get("split")
    if (
        not isinstance(craving, str)
        or len(craving) > preference_parser.MAX_PROMPT_LENGTH
        or slot not in recipe_finder.MEAL_SLOTS
        or not isinstance(split, dict)
        or set(split) != set(recipe_finder.MEAL_SLOTS)
        or any(
            type(share) is not int or not 0 <= share <= 100 or share % recipe_finder.SPLIT_STEP
            for share in split.values()
        )
    ):
        st.error("Check your meal shares and recipe preferences, then try again.")
        return
    state.update(slot=slot, split=split)
    _search(state, targets, user, craving.strip())


def _search(state, targets, user, craving):
    slot = state["slot"]
    budget = recipe_finder.slot_budget(targets, state["split"], slot)
    if budget["calories"] <= 0:
        st.error("This meal has 0% of the day. Raise it with + first.")
        return
    if not recipe_finder.database_ready():
        with st.spinner("Downloading the recipe catalog for first use..."):
            try:
                recipe_search.ensure_database()
            except recipe_search.RecipeDatabaseUnavailable as exc:
                st.error(str(exc))
                return
    with st.spinner("Finding recipes..."):
        filters = preference_parser.parse_preferences(craving, slot)
        if error := recipe_finder.nutrition_target_error(filters):
            st.error(error)
            return
        query = recipe_finder.build_query(filters, budget, db.get_profile(user["id"]))
        results, widened, matches = recipe_finder.search(query, budget)
    recipe_finder.log_request(slot, craving, matches)
    state.update(
        query=query, results=results, widened=widened, visible=recipe_finder.RESULTS_SHOWN,
        ai_used=bool(craving) and bool(preference_parser.get_api_key()),
        craving=craving, budget=budget, matches=matches, generated=None, generate_error=None,
    )
    # no recipe is close enough, so the AI makes one without the user asking again (SCRUM-31)
    if matches == 0:
        _generate(state)


def _generate(state):
    if not preference_parser.get_api_key():
        state.update(generated=None, generate_error="AI recipes need a GROQ_API_KEY, so only the closest matches are shown.")
        return
    query = state["query"]
    budget = recipe_finder.generation_budget(state["budget"], query)
    try:
        with st.spinner("Writing a recipe..."):
            draft = recipe_generator.generate_recipe(state["craving"], state["slot"], budget, query)
        with st.spinner("Checking ingredient nutrition with USDA..."):
            recipe = recipe_verifier.verify_recipe(draft, budget)
        same_ingredients = recipe["RecipeIngredientParts"] == draft["RecipeIngredientParts"] and all(
            abs(final - original) <= 0.5
            for final, original in zip(recipe["IngredientGrams"], draft["IngredientGrams"], strict=True)
        )
        with st.spinner("Finalizing cooking directions..."):
            recipe = recipe_generator.write_final_steps(recipe, query, reuse_draft=same_ingredients)
    except preference_parser.AIServiceError as error:
        # say what went wrong and what the user can do instead
        matches_below = " or pick one of the matches below" if state["results"] else ""
        state.update(generated=None, generate_error=(
            f"Could not make an AI recipe right now. {error} "
            f"Press Generate Custom AI Recipe to try again{matches_below}."
        ))
        return
    state.update(generated=recipe, generate_error=None, ingredient_substitutes={})


# badge colour and icon for each USDA result (SCRUM-116)
BADGES = {
    "verified": ("green", ":material/verified:"),
    "adjusted": ("blue", ":material/tune:"),
    "flagged": ("orange", ":material/flag:"),
    "unverified": ("gray", ":material/help:"),
}
BADGE_HELP = (
    "Each ingredient is matched to a USDA FoodData Central food and its nutrition is added up by weight. "
    "Verified: within 10% of this meal's calories. Adjusted: main ingredient quantities were updated to fit the budget. "
    "Off budget: too far from the meal's calories. Not verified: USDA couldn't check every ingredient."
)


def _render_ingredient_substitutes(recipe, index, state):
    key = f"finder_substitutes_{recipe['RecipeId']}_{index}"
    suggestions = state.setdefault("ingredient_substitutes", {})
    if st.button("I don't have this", key=key):
        try:
            with st.spinner("Finding alternatives..."):
                suggestions[index] = recipe_generator.suggest_substitutes(recipe, index, state["budget"], state["query"])
        except preference_parser.AIServiceError as error:
            st.error(f"Could not find alternatives. {error}")
    if index in suggestions:
        if not suggestions[index]:
            st.info("No suitable alternatives found.")
        for item in suggestions[index]:
            st.text(f"{item['quantity']} {item['name']}")
            st.text(item["note"])


def _render_verification_details(check, recipe, state):
    with st.expander("How USDA checked this"):
        ai = check["ai_estimate"]
        st.caption(f"The AI's own estimate was {round(ai['calories']):,} kcal · P {round(ai['protein_g'])}g · "
                   f"C {round(ai['carbs_g'])}g · F {round(ai['fat_g'])}g.")
        widths = [3, 1, 5, 1]
        for column, heading in zip(st.columns(widths), ("Ingredient", "Grams", "USDA food", "kcal")):
            column.caption(heading)
        for index, row in enumerate(check["ingredients"]):
            ingredient, grams, food, calories = st.columns(widths, vertical_alignment="center")
            with ingredient.popover(row["ingredient"], type="tertiary", icon=":material/swap_horiz:"):
                _render_ingredient_substitutes(recipe, index, state)
            grams.text(f"{row['grams']:g}")
            food.text(row["usda_food"])
            calories.text("—" if row["calories"] is None else f"{row['calories']:.1f}")


def _render_generated(state, user, log_date):
    if state.get("generate_error"):
        st.warning(state["generate_error"])
    recipe = state.get("generated")
    if not recipe:
        return
    st.subheader("AI recipe for you", anchor=False)
    if state.get("matches") == 0:
        st.caption("Nothing in the recipe database was close enough to this meal's budget, so the AI made this one.")
    with st.container(key="finder_generated"):
        minutes = recipe["CookTime"][2:-1]
        st.html(
            '<div style="display:flex;justify-content:space-between;gap:12px;align-items:baseline;">'
            f'<div class="finder-result-name">{escape(recipe["Name"])}</div>'
            f'<span class="finder-fit">{escape(recipe_finder.fit_label(recipe, state["query"]))}</span></div>'
            f'<div class="finder-result-meta">{round(recipe["Calories"]):,} kcal · '
            f'P {round(recipe["ProteinContent"])}g · C {round(recipe["CarbohydrateContent"])}g · '
            f'F {round(recipe["FatContent"])}g · {minutes} min</div>'
        )
        check = recipe.get("Verification")
        if check:
            color, icon = BADGES[check["status"]]
            st.badge(check["label"], icon=icon, color=color, help=BADGE_HELP)
            st.caption(check["reason"])
            if check["status"] != "unverified":
                misses = recipe_finder.generated_target_misses(recipe, state["query"])
                if misses:
                    st.caption(f"Nutrition targets missed ({'; '.join(misses)}).")
        with st.expander("Ingredients and steps", expanded=True):
            ingredients = "".join(
                f"<li>{escape(f'{quantity} {part}')}</li>"
                for quantity, part in zip(recipe["RecipeIngredientQuantities"], recipe["RecipeIngredientParts"])
            )
            instructions = "".join(f"<li>{escape(str(step))}</li>" for step in recipe["RecipeInstructions"])
            st.html(
                '<div class="finder-recipe-details">'
                f'<section><h4>Ingredients</h4><ul>{ingredients}</ul></section>'
                '<section class="finder-recipe-instructions">'
                f'<h4>Instructions</h4><ol>{instructions}</ol></section>'
                '</div>'
            )
        if check and check["ingredients"]:
            _render_verification_details(check, recipe, state)
        recipe_id = recipe["RecipeId"]
        saved = state.get("saved_generated_recipe_id") == recipe_id
        actions = st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center")
        save_controls = actions.container(key="finder_recipe_saved" if saved else "finder_recipe_unsaved", width="content")
        if save_controls.button(
            "Recipe Saved" if saved else "Save recipe",
            key="finder_save_generated",
            icon=":material/check:" if saved else ":material/bookmark:",
            type="primary",
        ):
            if saved:
                db.remove_saved_recipe(user["id"], recipe_id)
                state.pop("saved_generated_recipe_id", None)
            else:
                db.save_recipe(user["id"], recipe_id, recipe)
                state["saved_generated_recipe_id"] = recipe_id
            st.rerun()
        slot = state["slot"]
        if actions.button(
            "Add to diary",
            key="finder_add_to_diary",
            icon=":material/post_add:",
            type="primary",
        ):
            entries, missing = recipe_verifier.diary_ingredients(recipe)
            if missing:
                st.error(f"Could not add this recipe because nutrition is unavailable for {', '.join(missing)}.")
                return
            db.add_food_entries(user["id"], log_date, slot, entries)
            message = f"Added {len(entries)} ingredients to {'Snacks' if slot == 'Snack' else slot}."
            st.session_state["finder_diary_confirmation"] = (slot, message)
            st.session_state.pop("meal_request", None)
            st.session_state.pop(STATE_KEY, None)
            st.rerun()


def _render_results(state, user, log_date):
    if "results" not in state:
        return
    query, results = state["query"], state["results"]
    with st.expander("Search filters (from your text)", icon=":material/data_object:"):
        if state["craving"] and not state["ai_used"]:
            st.caption("AI reading is off (no GROQ_API_KEY), so only your profile and the calorie budget are used.")
        st.json(query)

    st.subheader("Best matches", anchor=False)
    if not results:
        st.info("No recipes match all of that. Try fewer conditions or another meal size.")
        return
    if state["widened"]:
        st.caption("Few recipes fit the calorie budget within 5%, so nearby matches are also shown.")
    for recipe in results[: state["visible"]]:
        _render_recipe(recipe, query, user, state["slot"], log_date)
    if len(results) > state["visible"] and st.button("Show more", key="finder_show_more"):
        state["visible"] = min(state["visible"] + recipe_finder.RESULTS_SHOWN, len(results))
        st.rerun()


def _render_recipe(recipe, query, user, slot, log_date):
    recipe_id = int(recipe["RecipeId"])
    with st.container(key=f"finder_result_{recipe_id}"):
        st.html(
            '<div style="display:flex;justify-content:space-between;gap:12px;align-items:baseline;">'
            f'<div class="finder-result-name">{escape(str(recipe["Name"]))}</div>'
            f'<span class="finder-fit">{escape(recipe_finder.fit_label(recipe, query))}</span></div>'
            f'<div class="finder-result-meta">{round(recipe["Calories"]):,} kcal · '
            f'P {round(recipe["ProteinContent"])}g · C {round(recipe["CarbohydrateContent"])}g · '
            f'F {round(recipe["FatContent"])}g · {escape(str(recipe.get("RecipeCategory", "")))}</div>'
        )
        if st.button("Add to diary", key=f"finder_add_recipe_{recipe_id}", icon=":material/post_add:"):
            # one serving, in whole numbers like the rest of the diary; the amount can be changed there
            nutrition = [int(round(recipe[column])) for column in
                         ("Calories", "ProteinContent", "CarbohydrateContent", "FatContent")]
            db.add_food_entry(user["id"], log_date, slot, str(recipe["Name"]), *nutrition)
            message = f"Added {recipe['Name']} to {'Snacks' if slot == 'Snack' else slot}."
            st.session_state["finder_diary_confirmation"] = (slot, message)
            st.session_state.pop("meal_request", None)
            st.session_state.pop(STATE_KEY, None)
            st.rerun()
