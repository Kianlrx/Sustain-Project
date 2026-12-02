from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from statistics import mean

import altair as alt
import pandas as pd
import streamlit as st

from services import db, targets as targets_service
from views.dashboard import COLORS
from views.weight import LB_PER_KG, weight_chart_data, weight_trend_layer


RANGE_DAYS = {"14D": 14, "1M": 30, "3M": 90, "1Y": 365}
MACROS = (
    ("Protein", "protein_g", 4, COLORS["protein"]),
    ("Carbs", "carbs_g", 4, COLORS["carbs"]),
    ("Fat", "fat_g", 9, COLORS["fat"]),
)
AVERAGE_COLOR = "#8a8a90"
HALF_DAY = timedelta(hours=12)
INTAKE_TOOLTIP = Path(__file__).resolve().parents[1] / "components" / "insights" / "intake_tooltip.html"

INSIGHTS_STYLES = """
<style>
    .block-container:has(.st-key-insights_date_range) { padding-top: calc(3.75rem + 24px); }
    .block-container:has(.st-key-insights_date_range) h1 { padding-top: 0; }
    [data-testid="stElementContainer"]:has(script[data-insights-tooltip]) { display: none; }
    .st-key-insights_overview [data-testid="stMetric"],
    .st-key-insights_calories, .st-key-insights_weight, .st-key-insights_macros {
        box-shadow: var(--sustain-box-shadow);
    }
    .st-key-insights_macros .insights-macro {
        display: grid;
        grid-template-columns: 1fr auto;
        gap: .35rem .75rem;
        margin-bottom: .85rem;
        color: var(--sustain-text);
        font-variant-numeric: tabular-nums;
    }
    .st-key-insights_macros .insights-macro:last-child { margin-bottom: 0; }
    .st-key-insights_macros .insights-macro-value { color: var(--sustain-secondary); }
    .st-key-insights_macros .insights-macro-track {
        grid-column: 1 / -1;
        height: 6px;
        border-radius: 999px;
        background: var(--sustain-border-strong);
        overflow: hidden;
    }
    .st-key-insights_macros .insights-macro-fill { height: 100%; border-radius: inherit; }
</style>
"""
INSIGHTS_STYLES += "<style>.sustain-intake-tooltip {" + "".join(
    f"--intake-{key.removesuffix('_g')}:{color};" for _, key, _, color in MACROS
) + "}</style>"


def _date_grain(start, end):
    span = (end - start).days + 1
    if span <= 31:
        return "Day"
    if span <= 120:
        return "Week"
    return "Month"


def _period_bounds(day, grain):
    if grain == "Week":
        monday = day - timedelta(days=day.weekday())
        return monday, monday + timedelta(days=6)
    if grain == "Month":
        return day.replace(day=1), day.replace(day=monthrange(day.year, day.month)[1])
    return day, day


def _date_periods(start, end, grain):
    first, last = _period_bounds(start, grain)
    while first <= end:
        yield first, last
        first, last = _period_bounds(last + timedelta(days=1), grain)


def _date_bounds(start, end):
    return pd.Timestamp(start, tz="UTC") - HALF_DAY, pd.Timestamp(end, tz="UTC") + HALF_DAY


def _date_label_format(start, end, grain):
    if grain == "Month":
        return "%b %y"
    return "%d %b" if start.year == end.year else "%d %b %y"


def _date_axis(field, start, end, grain):
    domain = [bound.isoformat() for bound in _date_bounds(start, end)]
    ticks = [max(start, first) for first, _ in _date_periods(start, end, grain)]
    return alt.X(
        field,
        title=grain,
        scale=alt.Scale(type="utc", domain=domain, nice=False, padding=0),
        axis=alt.Axis(
            values=[alt.DateTime(year=day.year, month=day.month, date=day.day, utc=True) for day in ticks],
            format=_date_label_format(start, end, grain),
            labelAngle=0,
            labelOverlap="greedy",
            grid=False,
        ),
    )


def _calorie_date_axis(start, end, grain):
    domain = [max(start, first).isoformat() for first, _ in _date_periods(start, end, grain)]
    date_format = _date_label_format(start, end, grain)
    padding = 0.22 if grain == "Day" else 0.35
    return alt.X(
        "visible_start:O",
        title=grain,
        scale=alt.Scale(type="band", domain=domain, paddingInner=padding, paddingOuter=padding / 2),
        axis=alt.Axis(
            labelExpr=f"utcFormat(toDate(datum.value), '{date_format}')",
            labelAngle=0,
            labelOverlap="greedy",
            grid=False,
        ),
    )


def _calorie_periods(days, start, end, grain):
    by_period = defaultdict(list)
    for day in days:
        first, _ = _period_bounds(date.fromisoformat(day["log_date"]), grain)
        by_period[first].append(day)

    averages = []
    for first, last in _date_periods(start, end, grain):
        entries = by_period.get(first)
        if entries:
            visible_start, visible_end = max(start, first), min(end, last)
            averages.append({
                "log_date": first.isoformat(),
                "visible_start": visible_start.isoformat(),
                "visible_end": visible_end.isoformat(),
                "logged_days": len(entries),
                "period_days": (visible_end - visible_start).days + 1,
                "grain": grain,
                **{key: mean(day[key] for day in entries) for key in db.FOOD_NUTRIENTS},
            })
    return averages


def _calorie_chart(days, start, end, average):
    grain = _date_grain(start, end)
    periods = _calorie_periods(days, start, end, grain)
    segments = []
    for period in periods:
        # Use the macro energy ratios to split the actual logged kcal.
        # This keeps the bar height consistent with the Diary total.
        energy = [period[key] * factor for _, key, factor, _ in MACROS]
        total_energy = sum(energy)
        parts = (
            [(label, period["calories"] * kcal / total_energy)
             for (label, _, _, _), kcal in zip(MACROS, energy)]
            if total_energy else [("Unspecified", period["calories"])]
        )
        parts = [(label, kcal) for label, kcal in parts if kcal > 0]
        bottom = 0
        for index, (label, kcal) in enumerate(parts):
            top = bottom + kcal
            segments.append({
                **period, "macro": label, "kcal": kcal, "bottom": bottom, "top": top,
                "top_segment": index == len(parts) - 1,
            })
            bottom = top

    labels = [label for label, _, _, _ in MACROS]
    colors = [color for _, _, _, color in MACROS]
    if any(segment["macro"] == "Unspecified" for segment in segments):
        labels.append("Unspecified")
        colors.append(AVERAGE_COLOR)

    height_limit = max(1, max(period["calories"] for period in periods) * 1.08)
    y_scale = alt.Scale(domain=[0, height_limit], nice=False)
    y_title = "kcal" if grain == "Day" else "Average kcal per logged day"
    top_corner = alt.ExprRef(expr="datum.top_segment ? 3 : 0")
    bar_chart = (
        alt.Chart(alt.Data(values=segments))
        .mark_rect(cornerRadiusTopLeft=top_corner, cornerRadiusTopRight=top_corner)
        .encode(
            x=_calorie_date_axis(start, end, grain),
            y=alt.Y("top:Q", title=y_title, scale=y_scale),
            y2="bottom:Q",
            color=alt.Color(
                "macro:N",
                scale=alt.Scale(domain=labels, range=colors),
                legend=alt.Legend(title=None, orient="bottom"),
            ),
            tooltip=[
                alt.Tooltip("visible_start:N", title="Intake period start"),
                alt.Tooltip("visible_end:N", title="Intake period end"),
                alt.Tooltip("grain:N", title="Period"),
                alt.Tooltip("logged_days:Q", title="Logged days"),
                alt.Tooltip("period_days:Q", title="Days in range"),
                alt.Tooltip("calories:Q", title="Average kcal per logged day", format=".8~f"),
                alt.Tooltip("protein_g:Q", title="Protein", format=".8~f"),
                alt.Tooltip("carbs_g:Q", title="Carbohydrates", format=".8~f"),
                alt.Tooltip("fat_g:Q", title="Fat", format=".8~f"),
            ],
        )
    )
    average_rule = (
        alt.Chart(alt.Data(values=[{"average": average}]))
        .mark_rule(color=AVERAGE_COLOR, opacity=0.75, strokeWidth=1.5, clip=True,
                   strokeDash=[1, 4], strokeCap="round")
        .encode(
            y=alt.Y("average:Q", title=y_title, scale=y_scale),
            tooltip=alt.Tooltip("average:Q", title="Average kcal per logged day", format=",.0f"),
        )
    )
    return (
        alt.layer(bar_chart, average_rule)
        .properties(height=385, background="transparent")
        .configure_axisY(minExtent=50, maxExtent=50)
        .configure_view(stroke=None)
    )


def _weight_chart(entries, start, end, unit, factor):
    line_start, _ = _date_bounds(start, end)
    logs, trend = weight_chart_data(entries, start, end, factor, line_start)
    logs = logs.drop(columns="note")
    logs["log_date"] = logs["date"].dt.strftime("%Y-%m-%d")
    logs["average"] = logs["date"].map(trend.set_index("date")["average"])
    x = _date_axis("date:T", start, end, _date_grain(start, end))
    scale = alt.Scale(zero=False, nice=True, padding=12)
    weigh_ins = alt.Chart(logs).mark_circle(color=COLORS["protein"], size=55, opacity=1).encode(
        x=x,
        y=alt.Y("weight:Q", title=f"Weight ({unit})", scale=scale),
        tooltip=[
            alt.Tooltip("log_date:N", title="Date"),
            alt.Tooltip("weight:Q", title=f"Weigh-in ({unit})", format=".1f"),
            alt.Tooltip("average:Q", title=f"Fitted trend ({unit})", format=".1f"),
        ],
    )
    trend_line = weight_trend_layer(trend, (end - start).days + 1, color=COLORS["neat"]).encode(
        x=x, y=alt.Y("average:Q", title=f"Weight ({unit})", scale=scale)
    )
    return (
        alt.layer(trend_line, weigh_ins)
        .properties(height=235, background="transparent")
        .configure_axisY(minExtent=50, maxExtent=50)
        .configure_view(stroke=None)
    )


def _render_macros(averages, targets):
    with st.container(border=True, key="insights_macros"):
        st.subheader("Average daily macros", anchor=False)
        if not averages:
            st.caption("Log food in the Diary to see your daily macro averages.")
            return
        markup = []
        for label, key, _, color in MACROS:
            value = averages[key]
            target = targets.get(key)
            comparison = f" / {target:,.0f}" if target is not None else ""
            progress = min(100, 100 * value / target) if target else 0
            track = (
                '<div class="insights-macro-track" aria-hidden="true">'
                f'<div class="insights-macro-fill" style="width:{progress:.2f}%;'
                f'background:{color}"></div></div>'
                if target else ""
            )
            markup.append(
                f'<div class="insights-macro"><span>{label}</span>'
                f'<span class="insights-macro-value">{value:,.1f}{comparison} g</span>'
                f'{track}</div>'
            )
        st.html("".join(markup))
        if targets:
            st.caption("Averages per logged day compared with your current targets.")


def render_insights_page():
    user_id = st.session_state.user["id"]
    today = date.today()
    today_iso = today.isoformat()
    first_food = db.get_first_food_log_date(user_id, today_iso)
    weigh_ins = db.get_weight_entries(user_id)
    first_weight = weigh_ins[0]["log_date"] if weigh_ins else today_iso
    first_day = date.fromisoformat(min(first_food or today_iso, first_weight, today_iso))
    window_key = f"insights_window_{user_id}"

    def select_range():
        st.session_state.pop(window_key, None)

    st.html(INSIGHTS_STYLES)
    st.title("Insights", anchor=False)
    with st.container(horizontal_alignment="center"):
        preset = st.segmented_control(
            "Date range", [*RANGE_DAYS, "All"], default="14D",
            key="insights_date_range", on_change=select_range, label_visibility="collapsed",
        ) or "14D"

        preset_start = first_day if preset == "All" else today - timedelta(days=RANGE_DAYS[preset] - 1)
        slider_start = min(first_day, preset_start)
        if slider_start < today:
            window = st.session_state.get(window_key, (preset_start, today))
            st.session_state[window_key] = tuple(max(slider_start, min(day, today)) for day in window)
            start, end = st.slider(
                "Visible dates", min_value=slider_start, max_value=today,
                key=window_key, format="MMM D, YYYY", label_visibility="collapsed",
            )
        else:
            start = end = today

    selected_dates = st.empty()
    overview = st.container(key="insights_overview")

    start_iso, end_iso = start.isoformat(), end.isoformat()
    days = db.get_daily_food_totals(user_id, start_iso, end_iso)
    visible_weights = [
        entry for entry in weigh_ins if start_iso <= entry["log_date"] <= end_iso
    ]
    averages = {key: mean(day[key] for day in days) for key in db.FOOD_NUTRIENTS} if days else {}
    targets, _ = db.get_targets(user_id)
    profile = db.get_profile(user_id) or {}
    if not targets and profile:
        targets = targets_service.calculate_targets(profile)
    targets = targets or {}
    unit, factor = ("lb", LB_PER_KG) if profile.get("measurement_units") == "Imperial" else ("kg", 1)
    logged_days = len(days)
    range_days = (end - start).days + 1
    start_label, end_label = (day.strftime("%d %b %Y").lstrip("0") for day in (start, end))
    selected_dates.caption(start_label if start == end else f"{start_label} – {end_label}")

    with overview:
        intake, coverage, weight, weekly = st.columns(4)
    average = averages.get("calories")
    calorie_target = targets.get("calories")
    intake.metric(
        "Average daily intake", f"{average:,.0f} kcal" if average is not None else "—",
        delta=f"Target {calorie_target:,} kcal" if calorie_target else None,
        delta_color="off", delta_arrow="off", border=True, height="stretch",
    )
    coverage.metric("Days with food logs", f"{logged_days} / {range_days}", border=True, height="stretch")
    change = rate = None
    if len(visible_weights) >= 2:
        first, last = visible_weights[0], visible_weights[-1]
        change = (last["weight_kg"] - first["weight_kg"]) * factor
        elapsed = (date.fromisoformat(last["log_date"]) - date.fromisoformat(first["log_date"])).days
        if elapsed >= 7:
            rate = change * 7 / elapsed
    weight.metric(
        "Weight change", f"{change:+.1f} {unit}" if change is not None else "—",
        border=True, height="stretch",
    )
    weekly.metric(
        "Weekly weight change", f"{rate:+.2f} {unit}/wk" if rate is not None else "—",
        help="Uses the first and last weigh-ins when they are at least seven days apart.",
        border=True, height="stretch",
    )

    with st.container(border=True, key="insights_calories"):
        st.subheader("Calorie consumption", anchor=False)
        if days:
            grain = _date_grain(start, end)
            grouping = (
                f"Each bar shows the {grain.lower()}'s average per logged day. " if grain != "Day" else ""
            )
            st.caption(
                f"{grouping}Dotted line · {average:,.0f} kcal/day across the selected range. "
                "Macro shares are estimated from logged grams."
            )
            st.altair_chart(_calorie_chart(days, start, end, average))
            st.html(INTAKE_TOOLTIP, unsafe_allow_javascript=True)
        else:
            st.caption("No food logged in this date range.")

    with st.container(border=True, key="insights_weight"):
        st.subheader("Weight trend", anchor=False)
        if visible_weights:
            st.caption("Blue dots show weigh-ins. The green line shows the fitted trend.")
            st.altair_chart(_weight_chart(weigh_ins, start, end, unit, factor))
        else:
            st.caption("No weigh-ins in this date range.")

    _render_macros(averages, targets)
