"""Streamlit screens for recording workouts and reviewing progress."""

import datetime
import logging
import os
import time
from contextlib import contextmanager
from threading import Lock
from types import SimpleNamespace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pandas as pd
import plotly.express as px
import streamlit as st

import workout_sheets as sheets
from workout_data import (
    EDITABLE_LOG_FIELDS,
    analysis_records,
    collect_history_changes,
    daily_progress,
    day_summary,
    e1rm_summary,
    exercise_kind,
    exercise_records,
    format_set,
    history_table,
    latest_exercise_record,
    merge_pending_rows,
    normalize_id,
    personal_records,
    prepare_log,
    previous_matching_set,
    set_comparison,
    template_exercise_ids,
    template_exercises,
    template_progress,
    unique_labels,
    valid_log_rows,
    validate_history_rows,
)

NO_TEMPLATE = "Select from Exercises"
ALL_EXERCISES = "All exercises"
SCREENS = ["Log", "Analysis", "History", "Templates"]
RPE_OPTIONS = [6.0, 6.5, 7.0, 7.5, 8.0, 8.5, 9.0, 9.5, 10.0]
HISTORY_RPE_OPTIONS = [value / 2 for value in range(2, 21)]
# Fixed axes and no toolbar: a swipe over a chart scrolls the page on phones.
PLOT_CONFIG = {"displayModeBar": False, "scrollZoom": False}
LOG_INPUT_KEYS = ("weight", "unit", "reps", "rpe", "memo")
MOBILE_CSS = """
<style>
@media (max-width: 600px) {
    /* Phone screens: keep Add Set within the first screen on an iPhone 12 Pro (390x844).
       The Streamlit toolbar is hidden; the app's Reload button covers reloading. */
    header[data-testid="stHeader"] { display: none; }
    .block-container { padding: 0.75rem 0.75rem 3rem; }
    h1 { font-size: 1.15rem !important; padding: 0 !important; }
    div[data-testid="stVerticalBlock"] { gap: 0.5rem; }
    div[data-testid="stForm"] { padding: 0.75rem; }
    button { min-height: 44px; }
    .st-key-reload button { min-height: 36px; }
    /* The floating table toolbar overlapped Add Set and the History heading. */
    div[data-testid="stElementToolbar"] { display: none !important; }
    .st-key-app_header div[data-testid="stHorizontalBlock"],
    .st-key-exercise_row div[data-testid="stHorizontalBlock"],
    .st-key-log_options div[data-testid="stHorizontalBlock"],
    div[data-testid="stForm"] div[data-testid="stHorizontalBlock"],
    div[data-testid="stDialog"] div[data-testid="stHorizontalBlock"] {
        flex-direction: row !important;
        flex-wrap: nowrap !important;
        gap: 0.5rem !important;
    }
    .st-key-app_header div[data-testid="stHorizontalBlock"] > div,
    .st-key-exercise_row div[data-testid="stHorizontalBlock"] > div,
    .st-key-log_options div[data-testid="stHorizontalBlock"] > div {
        min-width: 0 !important;
        width: auto !important;
    }
    div[data-testid="stForm"] div[data-testid="stHorizontalBlock"] > div[data-testid="column"],
    div[data-testid="stDialog"] div[data-testid="stHorizontalBlock"] > div[data-testid="column"] {
        width: auto !important;
        flex: 1 1 0% !important;
        min-width: 0 !important;
    }
    div[data-testid="stForm"] div[data-testid="stHorizontalBlock"] * {
        min-width: 0 !important;
    }
    /* The +/- steppers are rarely used and squeeze values such as -102.5 on phones;
       typing with the numeric keypad stays available. */
    div[data-testid="stNumberInput"] button {
        display: none !important;
    }
}
</style>
"""


LOGGER = logging.getLogger("workout_app")
if not LOGGER.handlers:  # The main script re-runs on every interaction; add the handler once.
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(message)s"))
    LOGGER.addHandler(_handler)
    LOGGER.setLevel(logging.INFO)


@contextmanager
def timed(operation):
    """Log how long sheet reads and writes take, to measure before optimising further."""
    started = time.perf_counter()
    details = {}
    try:
        yield details
    finally:
        extra = "".join(f" {key}={value}" for key, value in details.items())
        LOGGER.info("%s took %.2fs%s", operation, time.perf_counter() - started, extra)


@st.cache_resource
def app_zone(name):
    """Resolved once per server, so an invalid name is logged once, not on every call."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        LOGGER.warning("Time zone %r is not available; using UTC+9.", name)
        return datetime.timezone(datetime.timedelta(hours=9))


def local_today():
    """Today in the user's time zone; hosted servers usually run on UTC."""
    return datetime.datetime.now(app_zone(os.environ.get("APP_TIMEZONE") or "Asia/Tokyo")).date()


@st.cache_resource
def init_connection():
    return sheets.connect(dict(st.secrets["connections"]["gsheets"]))


@st.cache_data(ttl=3600, show_spinner=False)
def load_log(_spreadsheet):
    """Runs only on a cache miss (first load, Reload, a log save or TTL expiry).

    Rows appended before this read started are now part of it, so they leave the
    pending list; otherwise a row deleted in the sheet would reappear from it.
    Rows appended while reading stay pending and are de-duplicated by ID.
    """
    with timed("read Training Log") as details:
        log = read_and_prune(lambda: sheets.read_log(_spreadsheet), pending_store())
        details["rows"] = len(log)
    return log


def read_and_prune(read, store):
    with store.lock:
        already_saved = {normalize_id(row.get("ID")) for row in store.rows}
    log = read()
    with store.lock:
        store.rows[:] = [row for row in store.rows if normalize_id(row.get("ID")) not in already_saved]
    return log


@st.cache_data(ttl=3600, show_spinner=False)
def load_reference_data(_spreadsheet):
    with timed("read reference sheets"):
        return sheets.read_reference_data(_spreadsheet)


@st.cache_resource
def pending_store():
    """Rows appended through this server since the cached Training Log was read.

    Shared by all sessions, like the cache itself, so a set added on the phone is
    also visible in another browser without re-reading the whole sheet. The lock
    lives here too: the main script re-runs on every interaction, so a module-level
    lock in it would not be shared.
    """
    return SimpleNamespace(rows=[], lock=Lock())


@st.cache_data(ttl=3600, show_spinner=False, max_entries=8)
def cached_prepare_log(log, master):
    return prepare_log(log, master)


def clear_log_cache():
    """The next load_log call re-reads the sheet and prunes the pending rows."""
    load_log.clear()


def add_pending_row(row):
    store = pending_store()
    with store.lock:
        store.rows.append(row)


def load_data(spreadsheet):
    log = load_log(spreadsheet)
    store = pending_store()
    with store.lock:
        pending = list(store.rows)
    return (merge_pending_rows(log, pending), *load_reference_data(spreadsheet))


def save_changes(action, message, reset_keys=(), refresh="log", notices=()):
    """Share error handling; a toast confirms the save after the rerun.

    refresh: "append" shows the returned row without re-reading Training Log,
    "log" re-reads Training Log and "references" re-reads the other sheets.
    """
    try:
        with st.spinner("Saving…"), timed(f"save ({refresh})"):
            result = action()
    except Exception as error:
        st.error(f"Save failed: {error}")
        return
    st.session_state["pr_messages"] = list(notices)
    for key in reset_keys:
        st.session_state.pop(key, None)
    reset_history()
    st.session_state["success_msg"] = message
    if refresh == "references":
        load_reference_data.clear()
    elif refresh == "append" and isinstance(result, dict):
        add_pending_row(result)
        st.session_state["last_saved_id"] = result["ID"]
    else:
        clear_log_cache()
    st.rerun()


def reset_history():
    for key in list(st.session_state):
        if key.startswith(("history_original_", "editor_")):
            st.session_state.pop(key)


def exercise_label(exercises, exercise_id):
    """Name shown in menus; built once per load, with the ID only for shared names."""
    row = exercises[exercise_id]
    return row.get("display_name", row["exercise_name"])


def muscle_options(exercises):
    return ["All"] + sorted({
        row["target_muscle_group"] for row in exercises.values()
        if pd.notna(row.get("target_muscle_group"))
    })


def filtered_exercises(exercises, muscle):
    return [
        key for key, row in exercises.items()
        if muscle == "All" or row.get("target_muscle_group") == muscle
    ]


def selectbox(*args, **kwargs):
    """Avoid opening the mobile keyboard unless search is explicitly enabled.

    Keyed menus keep their value while another screen is shown.
    """
    if "key" in kwargs:
        kwargs.setdefault("persist_state", "page")
    return st.selectbox(
        *args, filter_mode="fuzzy" if st.session_state.get("search_selectors", False) else None,
        **kwargs,
    )


TEMPLATE_REQUIRED = ("template_id", "template_name", "exercise_ids")


def templates_available(templates):
    """Templates need the Template Master sheet with its key columns; the app never adds them."""
    return not templates.attrs.get("missing_sheet") and set(TEMPLATE_REQUIRED) <= set(templates.columns)


def template_map(templates):
    if not templates_available(templates):
        return {}
    return {row["template_id"]: row for row in templates.to_dict("records")}


def template_labels(templates_by_id):
    """Names, plus the ID only where two templates share a name."""
    return unique_labels({key: row["template_name"] for key, row in templates_by_id.items()})


def log_exercise_key(template_id):
    return "log_ex_select_normal" if template_id is None else f"log_template_exercise_{template_id}"


def current_log_exercise(templates):
    """Exercise chosen on Log, also when Log is not the screen being rendered.

    A remembered template that no longer exists falls back to the plain menu, as Log does.
    """
    template_id = st.session_state.get("template_selector")
    if template_id not in template_map(templates):
        template_id = None
    return st.session_state.get(log_exercise_key(template_id))


def select_next(key, options):
    current = st.session_state.get(key)
    position = options.index(current) if current in options else -1
    st.session_state[key] = options[(position + 1) % len(options)]


def select_log_exercise(log, exercises, templates):
    templates_by_id = template_map(templates)
    labels = template_labels(templates_by_id)
    template_id = None
    if templates_by_id:
        template_id = selectbox(
            "Template", [None] + list(templates_by_id), key="template_selector",
            format_func=lambda key: NO_TEMPLATE if key is None else f"Template: {labels[key]}",
            label_visibility="collapsed",
        )
    with st.expander("Date / muscle filter / menu search"):
        date = st.date_input(
            "Date", local_today(), format="YYYY/MM/DD", key="log_date", persist_state="page",
        )
        muscle = "All"
        if template_id is None:
            muscle = selectbox("Filter Muscle", muscle_options(exercises), key="log_muscle_filter")
        st.toggle("Enable typing to search menus", key="search_selectors", persist_state="page")
    if date != local_today():
        st.warning(f"Recording for {date:%Y/%m/%d}, not today.", icon="📅")
    label = lambda key: exercise_label(exercises, key)
    if template_id is None:
        return selectbox(
            "Exercise", filtered_exercises(exercises, muscle),
            format_func=label, key=log_exercise_key(None),
        ), date

    template = templates_by_id[template_id]
    options = template_exercises(template["exercise_ids"], exercises)
    if not options:
        st.warning("No exercises found in template")
        return None, date
    done = template_progress(log, options, date)
    key = log_exercise_key(template_id)
    if st.session_state.get(key) not in options:
        # Start at the first exercise without sets on this day.
        st.session_state[key] = next((option for option in options if not done[option]), options[0])
    with st.container(key="exercise_row"):
        exercise_col, next_col = st.columns([4, 1], vertical_alignment="bottom")
        with exercise_col:
            selected = selectbox(
                f"Exercise · {sum(1 for count in done.values() if count)}/{len(options)} done",
                options, key=key,
                format_func=lambda option: f"{'✓ ' if done[option] else ''}{label(option)}"
                + (f" · {done[option]} sets" if done[option] else ""),
            )
        next_col.button(
            "Next", key="next_exercise", on_click=select_next, args=(key, options),
            use_container_width=True,
        )
    if template.get("memo"):
        with st.expander("Template memo"):
            st.write(template["memo"])
    return selected, date


def display_text(value):
    if value is None or value == "" or (isinstance(value, float) and pd.isna(value)):
        return ""
    return f"{value:g}" if isinstance(value, float) else str(value)


def blank_missing(frame, columns):
    """Show optional values as text, blank when missing, instead of "None" or mixed types."""
    frame = frame.copy()
    for column in columns:
        if column in frame:
            frame[column] = frame[column].map(display_text)
    return frame


def render_record_table(records, key):
    st.dataframe(
        history_table(records), hide_index=True, width="stretch",
        column_config={"Date": st.column_config.DateColumn("Date", format="YYYY/MM/DD")},
    )
    # Built only while open, so the same records are not sent to the phone twice.
    details = st.expander("Details: unit, RPE, set type and memo", key=key, on_change="rerun")
    if not details.open:
        return
    with details:
        st.dataframe(
            blank_missing(records.sort_values(["Date", "_Row"], ascending=[False, True])[
                ["Date", "Weight", "Unit", "Reps", "RPE", "Set Type", "Memo"]
            ], ("RPE", "Set Type", "Memo")), hide_index=True, width="stretch",
            column_config={"Date": st.column_config.DateColumn("Date", format="YYYY/MM/DD")},
        )


@st.dialog("Exercise history", width="large")
def show_exercise_history(log, exercise_id, name, date):
    st.markdown(f"**{name}**")
    months = st.radio(
        "Period", [3, 6, None], horizontal=True, key=f"quick_period_{exercise_id}",
        format_func=lambda value: f"Last {value} months" if value else "All time",
    )
    records = analysis_records(log, exercise_id, months)
    if records.empty:
        st.info("No records in this period. Try All time.")
        return
    days = sorted(records["Date"].dt.date.unique(), reverse=True)
    past_days = [day for day in days if day < date]
    initial_day = past_days[0] if past_days else days[0]
    day = st.selectbox(
        "Workout date", [None] + days, index=days.index(initial_day) + 1,
        format_func=lambda value: value.strftime("%Y/%m/%d") if value else "All dates",
        key=f"quick_day_{exercise_id}_{months}",
        filter_mode="fuzzy" if st.session_state.get("search_selectors", False) else None,
    )
    if day is not None:
        records = records[records["Date"].dt.date == day]
    render_record_table(records, key="quick_history_details")


def seed(key, value):
    """Give a widget its default through Session State, so callbacks may change it later."""
    if key not in st.session_state:
        st.session_state[key] = value


def use_previous_set(exercise_id, record, units):
    st.session_state[f"weight_{exercise_id}"] = float(record["Weight"])
    st.session_state[f"reps_{exercise_id}"] = int(record["Reps"])
    if record.get("Unit") in units:
        st.session_state[f"unit_{exercise_id}"] = record["Unit"]


REST_TIMER_HTML = """
<div style="font-family:'Source Sans Pro',sans-serif;font-size:15px;color:#31333f;height:48px;
  display:flex;align-items:center">
  <div id="idle" style="display:flex;align-items:center;gap:6px">
    <span id="idleLabel">Rest</span>
    <button data-seconds="60">60s</button><button data-seconds="90">90s</button><button data-seconds="120">120s</button>
  </div>
  <div id="running" style="display:none;align-items:center;gap:6px">
    <strong id="left" style="min-width:84px;font-variant-numeric:tabular-nums"></strong>
    <button id="more">+30s</button><button id="stop">Stop</button>
  </div>
</div>
<style>
button { min-height:38px; padding:0 12px; border-radius:19px; font-size:15px; cursor:pointer;
  border:1px solid #d5d6da; background:#fff; color:#31333f; touch-action:manipulation; }
</style>
<script>
// Buttons are created once; the 0.5 s tick only updates text, so a tap is never lost
// to a replaced element. The end time lives in localStorage and is cleared once the
// rest is over, so it does not report "done" again later.
const KEY = "workoutRestEnd";
const memory = {};
const store = {
  get() { try { return Number(localStorage.getItem(KEY) || 0); } catch (e) { return memory.end || 0; } },
  set(value) { try { value ? localStorage.setItem(KEY, value) : localStorage.removeItem(KEY); } catch (e) { memory.end = value; } },
};
const idle = document.getElementById("idle"), running = document.getElementById("running");
const left = document.getElementById("left"), idleLabel = document.getElementById("idleLabel");
let audio = null, mode = null;
function unlockAudio() {
  try { audio = audio || new (window.AudioContext || window.webkitAudioContext)(); audio.resume(); } catch (e) {}
}
function beep() {
  try {
    const oscillator = audio.createOscillator(), gain = audio.createGain();
    oscillator.frequency.value = 880; oscillator.connect(gain); gain.connect(audio.destination);
    gain.gain.setValueAtTime(0.2, audio.currentTime); oscillator.start(); oscillator.stop(audio.currentTime + 0.4);
  } catch (e) {}
  if (navigator.vibrate) navigator.vibrate([200, 100, 200]);
}
function show(next) {
  if (mode === next) return;
  mode = next;
  idle.style.display = next === "idle" ? "flex" : "none";
  running.style.display = next === "running" ? "flex" : "none";
}
function tick() {
  const end = store.get();
  if (!end) { show("idle"); return; }
  const seconds = Math.ceil((end - Date.now()) / 1000);
  if (seconds > 0) {
    left.textContent = "Rest " + Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
    show("running");
  } else {
    store.set(0);
    idleLabel.textContent = "Rest done ✓";
    beep();
    show("idle");
  }
}
idle.querySelectorAll("button").forEach((button) => button.addEventListener("click", () => {
  unlockAudio(); store.set(Date.now() + Number(button.dataset.seconds) * 1000); idleLabel.textContent = "Rest"; tick();
}));
document.getElementById("more").addEventListener("click", () => { store.set(Math.max(store.get(), Date.now()) + 30000); tick(); });
document.getElementById("stop").addEventListener("click", () => { store.set(0); idleLabel.textContent = "Rest"; tick(); });
tick();
setInterval(tick, 500);
document.addEventListener("visibilitychange", tick);
</script>
"""


def render_rest_timer():
    """Counts down in the browser from a stored end time: no reruns or Sheets requests,
    and the remaining time is recomputed after switching tabs or unlocking the phone."""
    st.iframe(REST_TIMER_HTML, height=52)


def with_current(options, value):
    """Options plus the stored value, so opening and saving never replaces it."""
    return list(options) if value in options or value is None else [*options, value]


@st.dialog("Edit last set")
def edit_last_set(spreadsheet, row, units, set_types, missing=()):
    """Opens the just-saved set directly; saving reuses the History conflict checks.

    Columns Training Log does not have (``missing``) get no input, as in Log."""
    st.caption(describe_set(row))
    weight_col, reps_col = st.columns(2)
    changed = {
        "Weight": weight_col.number_input("Weight", value=float(row["Weight"]), step=1.0, format="%.1f", key="edit_last_weight"),
        "Reps": reps_col.number_input("Reps", value=int(row["Reps"]), min_value=0, step=1, key="edit_last_reps"),
    }
    choices = [field for field in ("Unit", "Set Type") if field not in missing]
    for field, column in zip(choices, st.columns(2) if choices else ()):
        options = with_current(units if field == "Unit" else set_types, row.get(field))
        changed[field] = column.selectbox(
            field, options, index=options.index(row[field]), key=f"edit_last_{field.split()[-1].lower()}",
            format_func=lambda value: value or "(none)",
        )
    if "RPE" not in missing:
        current_rpe = row.get("RPE") if pd.notna(row.get("RPE")) else None
        changed["RPE"] = st.pills(
            "RPE", with_current(RPE_OPTIONS, current_rpe), default=current_rpe, key="edit_last_rpe",
            format_func=lambda value: f"{value:g}",
        )
    if "Memo" not in missing:
        changed["Memo"] = st.text_input("Memo", value=row.get("Memo", ""), key="edit_last_memo")
    delete = st.checkbox("Delete this set", key="edit_last_delete")
    if st.button("Delete set" if delete else "Save", type="primary", use_container_width=True, key="edit_last_save"):
        edited = dict(row, **changed, Delete=delete)
        edits, deleted_ids = collect_history_changes([row], [edited])
        if not edits and not deleted_ids:
            st.info("No changes to save.")
            return
        save_changes(
            lambda: sheets.save_history(spreadsheet, edits, deleted_ids, [row]),
            "Deleted the last set." if deleted_ids else "Updated the last set.",
            reset_keys=["last_saved_id"] if deleted_ids else (),
        )


def plural(count, word):
    return f"{count} {word}" + ("" if count == 1 else "s")


def render_day_summary(log, date, exercises):
    labels = {key: exercise_label(exercises, key) for key in exercises}
    summary = day_summary(log, date, labels)
    day = "Today" if date == local_today() else f"{date:%Y/%m/%d}"
    title = (
        f"{day}: {plural(len(summary['exercises']), 'exercise')} · {plural(summary['sets'], 'working set')}"
        f" · {summary['active_days']}/7 days active"
    )
    with st.expander(title):
        if not summary["exercises"]:
            st.caption("No working sets on this day yet.")
        st.markdown("\n".join(f"- {name}: {plural(total, 'set')}" for name, total in summary["exercises"]))


def render_log(log, exercises, templates, units, set_types, spreadsheet, master_headers):
    exercise_id, date = select_log_exercise(log, exercises, templates)
    if exercise_id is None:
        return None
    exercise = exercises[exercise_id]
    kind = exercise_kind(exercise)
    assisted = kind == "assisted"
    # Validity and ID matching run once on the whole log; the helpers below work on this exercise only.
    exercise_log = exercise_records(valid_log_rows(log), exercise_id) if not log.empty else log
    dated_log = exercise_log[exercise_log["Date"].dt.date <= date] if not exercise_log.empty else exercise_log
    previous = latest_exercise_record(dated_log, exercise_id, allow_negative=assisted)
    default_unit = previous.get("Unit", "kg")
    default_set_type = "Main" if "Main" in set_types else set_types[0]
    seed(f"unit_{exercise_id}", default_unit if default_unit in units else units[0])
    seed(f"set_type_{exercise_id}", default_set_type)
    seed(f"weight_{exercise_id}", float(previous.get("Weight", 0)))
    seed(f"reps_{exercise_id}", int(previous.get("Reps", 10)))

    missing = set(log.attrs.get("missing_columns", ()))
    unit, set_type = st.session_state[f"unit_{exercise_id}"], ""
    # Outside the form so the screen always shows the unit and set type that will be saved.
    # A column Training Log does not have gets no input instead of silently dropping it.
    with st.container(key="log_options"):
        option_cols = iter(st.columns(2))
        if "Unit" not in missing:
            with next(option_cols):
                unit = st.selectbox("Unit", units, key=f"unit_{exercise_id}")
        if "Set Type" not in missing:
            with next(option_cols):
                set_type = st.selectbox(
                    "Set Type", set_types, key=f"set_type_{exercise_id}",
                    format_func=lambda value: value or "(none)",
                )
    matching = previous_matching_set(dated_log, date, set_type)
    # Copying a weight without its unit would record it in another unit.
    if matching is not None and (matching["Unit"] in units or "Unit" in missing):
        st.button(
            f"↺ Same as last time (set {matching['Set No.']}): "
            f"{format_set(matching['Weight'], matching['Unit'], matching['Reps'])}",
            key="use_previous_set", type="tertiary",
            on_click=use_previous_set, args=(exercise_id, matching, units),
        )
    with st.form("log_form"):
        weight_col, reps_col = st.columns(2)
        with weight_col:
            weight = st.number_input(
                f"Weight ({unit})", min_value=None if assisted else 0.0, step=1.0, format="%.1f",
                key=f"weight_{exercise_id}",
            )
        with reps_col:
            reps = st.number_input("Reps", min_value=0, step=1, key=f"reps_{exercise_id}")
        # RPE is rarely used, so it shares one collapsed row with the memo.
        rpe, memo = None, ""
        extras = [field for field in ("RPE", "Memo") if field not in missing]
        if extras:
            with st.expander(" / ".join(extras)):
                if "RPE" in extras:
                    rpe = st.pills(
                        "RPE", RPE_OPTIONS, key=f"rpe_{exercise_id}", format_func=lambda value: f"{value:g}",
                    )
                if "Memo" in extras:
                    memo = st.text_input("Memo", key=f"memo_{exercise_id}")
        submitted = st.form_submit_button("Add Set", type="primary", use_container_width=True)
    if missing:
        st.caption(f"Training Log has no {', '.join(sorted(missing))} column: not recorded.")

    if submitted:
        record = {
            "Date": date.strftime("%Y/%m/%d"),
            "ExerciseID": exercise_id,
            "Target": exercise.get("target_muscle_group", ""),
            "Weight": float(weight), "Unit": unit, "Reps": int(reps),
            "RPE": float(rpe) if rpe is not None else "", "Set Type": set_type, "Memo": memo,
        }
        records = personal_records(dated_log, float(weight), unit, int(reps), kind, set_type)
        rpe_text = f" @{rpe:g}" if rpe is not None else ""
        save_changes(
            lambda: sheets.append_log(spreadsheet, record, log.attrs["sheet_headers"], master_headers),
            f"Added: {exercise_label(exercises, exercise_id)} {weight:g} {unit} × {reps}{rpe_text}",
            reset_keys=[f"{field}_{exercise_id}" for field in LOG_INPUT_KEYS],
            refresh="append", notices=records,
        )

    last_row = last_saved_row(log)
    if last_row is not None:
        # Shown once a set was saved in this session: rest timer, then a direct edit.
        render_rest_timer()
        if st.button(
            f"✎ Edit last set: {last_row['Exercise']} "
            f"{format_set(last_row['Weight'], last_row['Unit'], last_row['Reps'], last_row.get('RPE'))}",
            key="edit_last_set", type="tertiary",
        ):
            edit_last_set(spreadsheet, last_row, units, set_types, missing)

    comparison = set_comparison(exercise_log, exercise_id, date)
    today = date == local_today()
    today_label = "Today" if today else f"{date:%Y/%m/%d}"
    if comparison.empty:
        st.caption("No sets yet. Add your first set above.")
    else:
        previous_date = comparison.attrs["previous_date"]
        st.dataframe(
            comparison, hide_index=True, width="stretch",
            column_config={
                "Set": st.column_config.NumberColumn("Set", width="small"),
                "Previous": f"Previous · {previous_date}" if previous_date else "Previous",
                "Today": today_label,
            },
        )
        done_today = int(comparison["Today"].ne("—").sum())
        st.caption(f"{today_label}: {done_today} sets · next is set {done_today + 1}")
    if kind == "loaded":
        estimate = e1rm_summary(exercise_log, date)
        parts = [
            f"{label} {value:.1f}" for label, value in
            ((today_label.lower(), estimate["day"]), ("previous", estimate["previous"]), ("best", estimate["best_before"]))
            if value is not None
        ]
        if parts:
            st.caption(f"Est. 1RM (kg): {' · '.join(parts)}")
    render_day_summary(log, date, exercises)
    if st.button("View history for this exercise", key="view_history", use_container_width=True):
        show_exercise_history(log, exercise_id, exercise["exercise_name"], date)
    return exercise_id


def last_saved_row(log):
    """The set saved last in this session, while it is still in the log."""
    key = st.session_state.get("last_saved_id")
    if not key or log.empty:
        return None
    rows = log[log["ID"] == key]
    if rows.empty or rows["Data Issues"].iloc[0]:
        return None
    row = rows.iloc[0].to_dict()
    same_day = log[log["Date"].dt.normalize() == row["Date"].normalize()]
    same_day = valid_log_rows(same_day)
    same_day = same_day[same_day["ExerciseID"].map(normalize_id) == normalize_id(row["ExerciseID"])].sort_values("_Row")
    row["Set No."] = int(same_day["ID"].tolist().index(key)) + 1
    return row


def all_sets_chart(records, show_estimate=True):
    plot = records.copy()
    plot["Set Type"] = plot["Set Type"].fillna("").replace("", "Unclassified")
    figure = px.scatter(
        plot, x="Date", y="Weight (kg)", size="Reps", color="Set Type",
        hover_data={"Date": "|%Y/%m/%d", "Weight (kg)": ":.1f", "Set Order": True,
                    "RPE": True, "Memo": True, "Estimated 1RM (kg)": show_estimate},
    )
    figure.update_traces(marker=dict(line=dict(width=1, color="DarkSlateGrey"), sizeref=0.5, sizemin=8))
    figure.update_layout(legend=dict(orientation="h", title=None))
    return figure


def render_analysis(log, exercises, spreadsheet, default_exercise=None):
    options = list(exercises)
    if default_exercise in options and st.toggle(
        "Use exercise selected in Log", value=True, key="analysis_follow_log", persist_state="page",
    ):
        exercise_id = default_exercise
        st.markdown(f"**{exercise_label(exercises, exercise_id)}**")
    else:
        exercise_id = selectbox(
            "Exercise", options, index=options.index(default_exercise) if default_exercise in options else 0,
            format_func=lambda key: exercise_label(exercises, key), key="analysis_exercise",
        )
    display = st.radio(
        "Display", ["Table", "Chart"], horizontal=True, key="analysis_display", persist_state="page",
    )
    months = selectbox(
        "Period", [3, 6, None], key="analysis_period",
        format_func=lambda value: f"Last {value} months" if value else "All time",
    )
    exercise = exercises[exercise_id]
    kind = exercise_kind(exercise)
    assisted, bodyweight = kind == "assisted", kind == "bodyweight"
    progress_column, progress_label = "Estimated 1RM (kg)", "Estimated 1RM (kg)"
    if assisted:
        progress_column, progress_label = "Weight (kg)", "Least assistance (kg)"
    elif bodyweight:
        progress_column, progress_label = "Reps", "Max reps"
    view = None
    if display == "Chart":
        views = [progress_label, "Max weight (kg)"]
        if kind == "loaded":
            views.append("Volume (kg)")
        views.append("All sets")
        view = selectbox("Chart", views, key="analysis_chart")
    include_warmups = st.checkbox(
        "Include warm-up sets", value=True, key="analysis_warmups", persist_state="page",
    )
    records = analysis_records(log, exercise_id, months, include_warmups)
    if records.empty:
        st.info("No records in this period. Try All time or include warm-up sets.")
        return
    if display == "Table":
        render_record_table(records, key="analysis_details")
        st.caption(f"{len(records)} sets · Newest workouts first · Original weight units")
        loaded = records.dropna(subset=["Estimated 1RM (kg)"]) if kind == "loaded" else records.iloc[0:0]
        if not loaded.empty:
            best = loaded.loc[loaded["Estimated 1RM (kg)"].idxmax()]
            st.caption(
                f"Best est. 1RM in period: {best['Estimated 1RM (kg)']:.1f} kg "
                f"({format_set(best['Weight'], best['Unit'], best['Reps'])} on {best['Date']:%Y/%m/%d})"
            )
        with st.expander("Exercise notes"):
            render_notes(exercise_id, exercise, spreadsheet)
        return
    records["Set Order"] = records.groupby(records["Date"].dt.normalize()).cumcount() + 1
    if assisted:
        records["Weight (kg)"] = records["Weight (kg)"].abs()
    if view == "All sets":
        figure = all_sets_chart(records, show_estimate=not (assisted or bodyweight))
    else:
        column = {"Max weight (kg)": "Weight (kg)", "Volume (kg)": "Volume (kg)"}.get(view, progress_column)
        aggregation = "min" if assisted and view == progress_label else "max"
        if view == "Volume (kg)":
            aggregation = "sum"
        progress = daily_progress(records, column, aggregation)
        figure = px.line(progress, x="Date", y=column, markers=True, labels={column: view})
        figure.update_traces(hovertemplate="%{x|%Y/%m/%d}<br>%{y:.1f}<extra></extra>")
    figure.update_layout(xaxis_title=None, margin=dict(l=10, r=10, t=20, b=10), dragmode=False)
    figure.update_xaxes(fixedrange=True)
    figure.update_yaxes(fixedrange=True)
    st.plotly_chart(figure, width="stretch", config=PLOT_CONFIG)
    start, end = records["Date"].min(), records["Date"].max()
    st.caption(f"{start:%Y/%m/%d} – {end:%Y/%m/%d} · {len(records)} sets · Period ends on the latest recorded date")
    if assisted or bodyweight:
        st.caption("Progress uses repetitions for bodyweight exercises and assistance for assisted exercises; less assistance means less support.")
    best_col, weight_col, count_col = st.columns(3)
    best = records[progress_column].min() if assisted else records[progress_column].max()
    best_col.metric(progress_label, f"{best:.1f}" if pd.notna(best) else "–")
    weight_col.metric("Max weight (kg)", f"{records['Weight (kg)'].max():.1f}")
    count_col.metric("Sets in period", len(records))
    if view == "All sets":
        st.dataframe(
            blank_missing(records[["Date", "Set Order", "Weight", "Unit", "Reps", "RPE", "Set Type", "Memo"]],
                          ("RPE", "Set Type", "Memo")),
            hide_index=True, width="stretch",
            column_config={"Date": st.column_config.DateColumn("Date", format="YYYY/MM/DD")},
        )
    with st.expander("Exercise notes"):
        render_notes(exercise_id, exercise, spreadsheet)


def render_notes(exercise_id, exercise, spreadsheet):
    muscle_col, equipment_col, category_col = st.columns(3)
    muscle_col.markdown(f"**Sub Muscle:** {exercise.get('sub_muscle_group', '-')}")
    equipment_col.markdown(f"**Equipment:** {exercise.get('equipment_type', '-')}")
    category_col.markdown(f"**Category:** {exercise.get('exercise_category', '-')}")
    description = exercise.get("description", "")
    description = "" if pd.isna(description) else str(description)
    description = st.text_area(
        "Description / Notes", value=description, height=100,
        key=f"analysis_desc_edit_{exercise_id}",
    )
    if st.button("Save Description", key="save_desc_analysis"):
        save_changes(
            lambda: sheets.save_description(spreadsheet, exercise_id, description),
            "Description updated!",
            refresh="references",
        )


HISTORY_HIDDEN = (
    "ID", "ExerciseID", "Date", "Target", "Weight (kg)", "Volume (kg)", "Estimated 1RM (kg)",
    "Original Date", "Original Weight", "Original Reps", "Original RPE",
    "Original Unit", "Original Set Type", "Original Memo", "Data Issues", "_Row",
)


# The editor shows an empty-string option as "None"; a single space reads as blank.
BLANK_RPE = " "


def rpe_label(value):
    return f"{value:g}" if pd.notna(value) and str(value).strip() else BLANK_RPE


def rpe_value(label):
    return float(label) if label is not None and pd.notna(label) and str(label).strip() else float("nan")


def history_columns(units, set_types, rpe_labels=()):
    return {
        **{column: None for column in HISTORY_HIDDEN},
        # Pixel widths fit Delete, Set, Weight, Reps and RPE with readable headers on a
        # 390px iPhone screen; editable headers carry an extra pencil icon.
        "Delete": st.column_config.CheckboxColumn("Del", width=64, default=False),
        "Exercise": st.column_config.TextColumn("Exercise", disabled=True),
        "Set No.": st.column_config.NumberColumn("Set", disabled=True, width=44),
        "Weight": st.column_config.NumberColumn("Weight", format="%g", step=0.5, width=92),
        "Unit": st.column_config.SelectboxColumn("Unit", options=units, width=72),
        "Reps": st.column_config.NumberColumn("Reps", min_value=0, step=1, width=76),
        # Picked from a list so a blank RPE stays blank instead of reading "None".
        "RPE": st.column_config.SelectboxColumn("RPE", options=list(rpe_labels), width=72),
        "Set Type": st.column_config.SelectboxColumn("Set Type", options=set_types),
        "Memo": st.column_config.TextColumn("Memo"),
    }


def render_problems(log):
    if log.empty:
        return
    problems = log[log["Data Issues"].map(len).gt(0)]
    if problems.empty:
        return
    with st.expander(f"⚠️ {len(problems)} record(s) need correction"):
        display = problems[["ID", "ExerciseID", "Exercise", "Original Date",
                            "Original Weight", "Original Reps", "Data Issues"]].copy()
        display["Sheet Row"] = problems["_Row"] + 2
        display["Data Issues"] = display["Data Issues"].map(", ".join)
        # Text keeps malformed source values visible in a mixed-type table.
        st.dataframe(display.astype(str), hide_index=True)
        st.caption("Correct the listed values in Training Log, then click Reload. Original values are preserved.")


def describe_set(row):
    return (
        f"{row['Date']:%Y/%m/%d} · {row['Exercise']} · set {row['Set No.']} · "
        f"{format_set(row['Weight'], row['Unit'], row['Reps'], row.get('RPE'))}"
    )


@st.dialog("Confirm changes")
def confirm_history_save(spreadsheet, edits, deleted_ids, originals):
    """List every affected set vertically, so it can be checked without scrolling a table."""
    by_id = {normalize_id(row["ID"]): row for row in originals}
    st.markdown(f"**Delete {len(deleted_ids)} set(s):**")
    st.markdown("\n".join(f"- {describe_set(by_id[key])}" for key in deleted_ids))
    if edits:
        st.markdown(f"**Update {len(edits)} set(s):**")
        st.markdown("\n".join(
            f"- {describe_set(by_id[key])}: "
            + ", ".join(f"{field} → {'' if pd.isna(value) else value}" for field, value in changes.items())
            for key, changes in edits.items()
        ))
    st.caption("Deleted sets cannot be restored from the app.")
    confirm_col, cancel_col = st.columns(2)
    if confirm_col.button("Delete", type="primary", use_container_width=True, key="confirm_history"):
        save_changes(
            lambda: sheets.save_history(spreadsheet, edits, deleted_ids, originals),
            f"Changes applied (deleted {len(deleted_ids)}, updated {len(edits)}).",
        )
    if cancel_col.button("Cancel", use_container_width=True, key="cancel_history"):
        st.rerun()


def render_history(log, units, set_types, spreadsheet):
    render_problems(log)
    if log.empty:
        st.info("No data available.")
        return
    log = valid_log_rows(log)
    if log.empty:
        st.info("No valid records to edit. Check the records needing correction above.")
        return
    months = log["Date"].dt.strftime("%Y/%m")
    available_months = sorted(months.dropna().unique(), reverse=True)
    current_month = local_today().strftime("%Y/%m")
    month_col, date_col = st.columns(2)
    with month_col:
        month = selectbox(
            "Month", available_months, key="history_month",
            index=available_months.index(current_month) if current_month in available_months else 0,
        )
    monthly_log = log[months == month]
    set_counts = monthly_log.groupby(monthly_log["Date"].dt.date).size().sort_index(ascending=False)
    with date_col:
        date = selectbox(
            "Date", list(set_counts.index), key=f"history_date_{month}",
            format_func=lambda day: f"{day:%m/%d} ({set_counts[day]} sets)",
        )
    daily_log = monthly_log[monthly_log["Date"].dt.date == date].sort_values("_Row").copy()
    exercise_ids = daily_log["ExerciseID"].map(normalize_id)
    daily_log["Set No."] = daily_log.groupby(exercise_ids).cumcount() + 1
    # IDs identify exercises; a shared name gets its ID so two exercises are not merged.
    labels = unique_labels(dict(zip(exercise_ids, daily_log["Exercise"])))
    daily_log["Exercise"] = exercise_ids.map(labels)
    exercise = next(iter(labels))
    if len(labels) > 1:
        # One exercise at a time keeps weight and reps on a phone screen.
        exercise = selectbox(
            "Exercise", [*labels, ALL_EXERCISES], key=f"history_exercise_{date}",
            format_func=lambda key: labels.get(key, key),
        )
    if exercise != ALL_EXERCISES:
        daily_log = daily_log[exercise_ids == exercise]
    # The Unit column sits off-screen on a phone, so the heading says which unit the weights use.
    # day_units only labels the heading; the Unit column still offers every unit from Constants.
    day_units = list(dict.fromkeys(daily_log["Unit"].map(display_text)))
    unit_note = day_units[0] if len(day_units) == 1 and day_units[0] else "mixed units: see Unit column"
    title = labels[exercise] if exercise != ALL_EXERCISES else ALL_EXERCISES
    st.markdown(f"**{title}** · {date:%Y/%m/%d} · {unit_note}")

    snapshot_key = f"history_original_{date}_{exercise}"
    if snapshot_key not in st.session_state:
        snapshot = daily_log.copy()
        snapshot.insert(0, "Delete", False)
        st.session_state[snapshot_key] = snapshot
    snapshot = st.session_state[snapshot_key]
    # Delete sits next to the set it removes; the confirmation lists each set again.
    missing = set(log.attrs.get("missing_columns", ()))
    columns = [column for column in ("Delete", "Set No.", "Weight", "Reps", "RPE", "Unit", "Set Type", "Memo")
               if column not in missing]
    if exercise == ALL_EXERCISES:
        columns.insert(5, "Exercise")
    st.caption("Tick Del to delete a set or edit cells, then Apply. Swipe the table for more columns.")
    shown = snapshot.assign(RPE=snapshot["RPE"].map(rpe_label))
    # History keeps the full 1-10 range for corrections; Log shows only the common 6-10.
    rpe_labels = list(dict.fromkeys([BLANK_RPE, *map(rpe_label, HISTORY_RPE_OPTIONS), *shown["RPE"]]))
    edited = st.data_editor(
        shown, hide_index=True, width="stretch", column_order=columns,
        column_config=history_columns(units, set_types, rpe_labels),
        disabled=[column for column in snapshot
                  if column not in (*EDITABLE_LOG_FIELDS, "Delete") or column in missing],
        key=f"editor_{date}_{exercise}",
    )
    if st.button("Apply changes", type="primary", use_container_width=True, key="apply_history"):
        originals = snapshot.to_dict("records")
        edited_rows = edited.assign(RPE=edited["RPE"].map(rpe_value)).to_dict("records")
        problems = validate_history_rows(edited_rows)
        if problems:
            st.error("Fix these values before saving:\n\n" + "\n".join(f"- {problem}" for problem in problems))
            return
        edits, deleted_ids = collect_history_changes(originals, edited_rows)
        if not edits and not deleted_ids:
            st.info("No changes to save.")
            return
        if deleted_ids:
            confirm_history_save(spreadsheet, edits, deleted_ids, originals)
            return
        save_changes(
            lambda: sheets.save_history(spreadsheet, edits, deleted_ids, originals),
            f"Changes applied (updated {len(edits)}).",
        )


def keep_missing_ids(selected, original_ids, missing):
    """Put IDs absent from Exercise Master back at their original positions."""
    result = list(selected)
    for key in missing:
        result.insert(min(original_ids.index(key), len(result)), key)
    return result


def render_template_form(exercises, spreadsheet, template=None, has_memo=True):
    """Creation and editing use the same fields, filtering and validation."""
    editing = template is not None
    template = template if editing else {}
    template_id = template.get("template_id")
    prefix = f"edit_template_{template_id}" if editing else "new_template"
    name = st.text_input(
        "Template Name", value=template.get("template_name", ""),
        placeholder="e.g., Chest Day", key=f"{prefix}_name",
    )
    muscle = selectbox(
        "Filter Exercises by Muscle", muscle_options(exercises), key=f"{prefix}_muscle"
    )
    original_ids = template_exercise_ids(template.get("exercise_ids", ""))
    existing = template_exercises(template.get("exercise_ids", ""), exercises)
    missing = [key for key in dict.fromkeys(original_ids) if key not in exercises]
    selected = st.session_state.get(f"{prefix}_exercises", existing)
    # Keep chosen exercises available when the muscle filter changes.
    options = list(dict.fromkeys(filtered_exercises(exercises, muscle) + selected + existing))
    exercise_ids = st.multiselect(
        "Select Exercises (Order is preserved)", options, default=existing,
        format_func=lambda key: exercise_label(exercises, key), key=f"{prefix}_exercises",
        filter_mode="fuzzy" if st.session_state.get("search_selectors", False) else None,
    )
    drop_missing = False
    if missing:
        st.warning(
            f"Exercise ID(s) not in Exercise Master: {', '.join(missing)}. "
            "They stay in this template unless you remove them."
        )
        drop_missing = st.checkbox("Remove these IDs when saving", key=f"{prefix}_drop_missing")
    memo = ""
    if has_memo:
        memo = st.text_area(
            "Template Memo", value=template.get("memo", ""), key=f"{prefix}_memo"
        )
    if not st.button(
        "Update Template" if editing else "Save Template", type="primary", key=f"{prefix}_save",
        use_container_width=True,
    ):
        return
    name = name.strip()
    if not drop_missing:
        exercise_ids = keep_missing_ids(exercise_ids, original_ids, missing)
    if not name:
        st.error("Please enter a template name.")
        return
    if name.lower() == NO_TEMPLATE.lower():
        st.error("This template name is reserved. Please pick another.")
        return
    if not exercise_ids:
        st.error("Please select at least one exercise.")
        return
    record = {"template_name": name, "exercise_ids": "|".join(exercise_ids)}
    if has_memo:
        record["memo"] = memo
    reset_keys = ()
    if not editing:
        record["created_at"] = local_today().strftime("%Y/%m/%d")
        reset_keys = [f"{prefix}_{field}" for field in ("name", "muscle", "exercises", "memo")]
    save_changes(
        lambda: sheets.save_template(spreadsheet, record, template_id, expected=template if editing else None),
        f"Template '{name}' {'updated' if editing else 'saved'}!", reset_keys,
        refresh="references",
    )


@st.dialog("Delete templates")
def confirm_template_delete(spreadsheet, expected_rows, labels):
    st.write("Delete these templates? Workout records are not affected.")
    st.markdown("\n".join(f"- {label}" for label in labels))
    confirm_col, cancel_col = st.columns(2)
    if confirm_col.button("Delete", type="primary", use_container_width=True, key="confirm_templates"):
        save_changes(
            lambda: sheets.delete_templates(spreadsheet, list(expected_rows), expected_rows),
            f"Deleted {len(expected_rows)} template(s).",
            refresh="references",
        )
    if cancel_col.button("Cancel", use_container_width=True, key="cancel_templates"):
        st.rerun()


def render_templates(exercises, templates, spreadsheet):
    if not templates_available(templates):
        st.info(
            "Templates are off: the spreadsheet needs a 'Template Master' sheet with "
            f"{', '.join(TEMPLATE_REQUIRED)} columns. The app does not change the sheet itself."
        )
        return
    has_memo = "memo" in templates.columns
    templates_by_id = template_map(templates)
    labels = template_labels(templates_by_id)
    with st.expander("Create New Template", expanded=not templates_by_id):
        render_template_form(exercises, spreadsheet, has_memo=has_memo)
    if templates_by_id:
        with st.expander("Edit Existing Template", expanded=False):
            template_id = selectbox(
                "Select Template", list(templates_by_id),
                format_func=lambda key: labels[key], key="edit_template_selector_tid",
            )
            render_template_form(exercises, spreadsheet, templates_by_id[template_id], has_memo)

    st.markdown("#### Saved templates")
    if not templates_by_id:
        st.info("No templates saved yet.")
        return
    display = templates.copy()
    display.insert(0, "Delete", False)
    display["Template"] = display["template_id"].map(labels)
    display["Exercises"] = display["exercise_ids"].map(
        lambda value: ", ".join(exercise_label(exercises, key) for key in template_exercises(value, exercises))
    )
    edited = st.data_editor(
        display, hide_index=True, width="stretch",
        disabled=[column for column in display if column != "Delete"],
        column_order=["Delete", "Template", "Exercises", *(["memo"] if has_memo else [])],
        column_config={
            "Delete": st.column_config.CheckboxColumn("Delete", width="small", default=False),
            "Template": st.column_config.TextColumn("Template"),
            "Exercises": st.column_config.TextColumn("Exercises", width="large"),
            "memo": st.column_config.TextColumn("Memo"),
        },
        key="template_list_editor",
    )
    if st.button("Delete selected templates", use_container_width=True, key="delete_templates"):
        chosen = edited.loc[edited["Delete"], "template_id"].tolist()
        if not chosen:
            st.warning("No templates selected for deletion.")
            return
        confirm_template_delete(
            spreadsheet, {key: templates_by_id[key] for key in chosen},
            [f"{labels[key]}: {display.loc[display['template_id'] == key, 'Exercises'].iloc[0]}" for key in chosen],
        )


def reload_all():
    reset_history()
    for key in list(st.session_state):
        if key.startswith(tuple(f"{field}_" for field in LOG_INPUT_KEYS)):
            st.session_state.pop(key)
    sheets.clear_sheet_cache()
    clear_log_cache()
    load_reference_data.clear()
    cached_prepare_log.clear()


def main():
    st.set_page_config(page_title="Workout Tracker", layout="wide", page_icon="💪")
    st.markdown(MOBILE_CSS, unsafe_allow_html=True)
    with st.container(key="app_header"):
        title_col, reload_col = st.columns([5, 2], vertical_alignment="center")
        title_col.title("Workout Tracker")
        reload_col.button("Reload", use_container_width=True, key="reload", on_click=reload_all)
    if message := st.session_state.pop("success_msg", None):
        st.toast(message, icon="✅")
    for record in st.session_state.pop("pr_messages", []) or []:
        st.toast(record, icon="🏆", duration="long")
    try:
        spreadsheet = init_connection()
        with st.spinner("Loading…"):
            log, master, constants, templates = load_data(spreadsheet)
        if master.empty or constants.empty:
            st.warning("Could not load Master or Constants data. Please check the spreadsheet.")
            return
        log = cached_prepare_log(log, master)
        set_types = [""] + constants.loc[constants["Category"] == "SetType", "Value"].dropna().unique().tolist()
        units = constants.loc[constants["Category"] == "Unit", "Value"].dropna().unique().tolist()
        exercises = {
            normalize_id(row["exercise_id"]): row
            for row in master.sort_values("exercise_name", key=lambda names: names.astype(str).str.lower()).to_dict("records")
        }
        display_names = unique_labels({key: row["exercise_name"] for key, row in exercises.items()})
        for key, row in exercises.items():
            row["display_name"] = display_names[key]
    except Exception as error:
        st.error(f"Failed to load workout data: {error}")
        return
    if not units:
        st.error("Constants sheet must contain at least one Unit.")
        return
    if not log.empty:
        notices = []
        unknown = int(log["Exercise"].str.startswith("Unknown ExerciseID: ").sum())
        if unknown:
            notices.append(f"{unknown} with unknown exercise IDs")
        problems = int(log["Data Issues"].map(len).gt(0).sum())
        if problems:
            notices.append(f"{problems} excluded for invalid values")
        if notices:
            st.caption(f"⚠️ Records: {'; '.join(notices)}. Details in History.")
    # Only the open screen runs, so typing on Log does not redraw charts and editors.
    log_tab, analysis_tab, history_tab, templates_tab = st.tabs(SCREENS, key="screen", on_change="rerun")
    if log_tab.open:
        with log_tab:
            render_log(log, exercises, templates, units, set_types, spreadsheet, master.attrs["sheet_headers"])
    if analysis_tab.open:
        with analysis_tab:
            render_analysis(log, exercises, spreadsheet, current_log_exercise(templates))
    if history_tab.open:
        with history_tab:
            render_history(log, units, set_types, spreadsheet)
    if templates_tab.open:
        with templates_tab:
            render_templates(exercises, templates, spreadsheet)


if __name__ == "__main__":
    main()
