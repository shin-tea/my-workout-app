"""Workout calculations and sheet request builders, without UI or network access."""

import math
from collections import Counter
from numbers import Real

import pandas as pd


def unique_labels(names, id_label="ID"):
    """Map key -> name, adding the key only where several keys share a name."""
    counts = Counter(str(name) for name in names.values())
    return {
        key: f"{name} ({id_label} {key})" if counts[str(name)] > 1 else str(name)
        for key, name in names.items()
    }


def normalize_id(value):
    if pd.isna(value):
        return ""
    text = str(value).strip()
    return text[:-2] if text.endswith(".0") else text


def resolve_exercise_names(log, master):
    """Treat the master ID as authoritative, including for historical records."""
    if not {"exercise_id", "exercise_name"}.issubset(master.columns):
        raise ValueError("Exercise Master requires exercise_id and exercise_name columns.")
    keys = master["exercise_id"].map(normalize_id)
    if keys.eq("").any() or keys.duplicated().any():
        raise ValueError("Exercise Master contains blank or duplicate exercise IDs.")
    if master["exercise_name"].fillna("").astype(str).str.strip().eq("").any():
        raise ValueError("Exercise Master contains blank exercise names.")
    result = log.copy()
    if result.empty:
        return result
    if "ExerciseID" not in result.columns:
        raise ValueError("Training Log requires an ExerciseID column.")
    names = dict(zip(keys, master["exercise_name"]))
    log_keys = result["ExerciseID"].map(normalize_id)
    result["Exercise"] = log_keys.map(names).fillna("Unknown ExerciseID: " + log_keys)
    return result


def exercise_records(log, exercise_id):
    return log[log["ExerciseID"].map(normalize_id).eq(normalize_id(exercise_id))]


OPTIONAL_LOG_FIELDS = ("Unit", "RPE", "Set Type", "Memo")


def prepare_log(log, master):
    """Prepare a single consistent dataframe for all screens.

    Optional columns missing from Training Log are added as blanks for display only
    and listed in ``attrs["missing_columns"]``; nothing is written to them.
    """
    result = resolve_exercise_names(log, master)
    headers = log.attrs.get("sheet_headers", list(log.columns))
    missing = [field for field in OPTIONAL_LOG_FIELDS if field not in headers and field not in log.columns]
    for field in missing:
        result[field] = pd.Series("kg" if field == "Unit" else "", index=result.index, dtype=object)
        # Conflict checks compare with the sheet, where the column reads as blank.
        result[f"Original {field}"] = pd.Series("", index=result.index, dtype=object)
    result.attrs["missing_columns"] = missing
    if result.empty:
        return result
    result["ID"] = result["ID"].map(normalize_id)
    result["_Row"] = range(len(result))
    for field in ("Date", "Weight", "Reps"):
        result[f"Original {field}"] = result[field]
    # A bare number is not a workout date (pandas would otherwise treat it as Unix time).
    dates = result["Date"].where(~result["Date"].map(lambda value: isinstance(value, Real)))
    result["Date"] = pd.to_datetime(dates, format="mixed", errors="coerce")
    for field in ("Weight", "Reps"):
        values = pd.to_numeric(result[field], errors="coerce")
        result[field] = values.where(values.map(lambda value: pd.notna(value) and math.isfinite(value)))
    # RPE is optional: blanks (""), text and out-of-range values become missing instead of
    # leaving a mixed text/number column that Streamlit renders and edits as text.
    if "RPE" in result:
        # Conflict checks compare against the sheet's value, so keep it as read.
        result["Original RPE"] = result["RPE"]
        rpe = pd.to_numeric(result["RPE"], errors="coerce")
        result["RPE"] = rpe.where(rpe.between(1, 10))
    # gspread turns a memo such as "5" into the number 5; text columns stay text so
    # tables and the History editor never see a mixed or numeric column.
    for field in TEXT_FIELDS:
        if field in result:
            result[field] = result[field].map(text_cell)
    issues = [[] for _ in range(len(result))]
    invalid = {field: result[field].isna() for field in ("Date", "Weight", "Reps")}
    invalid["Reps"] |= result["Reps"].lt(0) | result["Reps"].mod(1).ne(0)
    invalid["ID"] = result["ID"].eq("") | result["ID"].duplicated(keep=False)
    for field, mask in invalid.items():
        for index, bad in enumerate(mask):
            if bad:
                issues[index].append(field)
    result["Data Issues"] = issues
    units = result.get("Unit", pd.Series("kg", index=result.index))
    is_lbs = units.map(is_pound_unit)
    result["Weight (kg)"] = result["Weight"].where(~is_lbs, result["Weight"] * 0.453592)
    result["Estimated 1RM (kg)"] = estimated_1rm(result["Weight (kg)"], result["Reps"])
    result["Volume (kg)"] = result["Weight (kg)"].abs() * result["Reps"]
    return result


TEXT_FIELDS = ("Unit", "Set Type", "Memo")


def text_cell(value):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ""
    return str(value)


def is_pound_unit(unit):
    return str(unit).strip().lower() in ("lb", "lbs", "pound", "pounds")


WARMUP_SET_TYPES = ("up", "warmup", "warm-up", "warm up")


def is_warmup(set_type):
    return str(set_type).strip().lower() in WARMUP_SET_TYPES


def warmup_mask(frame):
    """Boolean warm-up flags; also boolean for an empty frame, where map() is not."""
    if "Set Type" not in frame:
        return pd.Series(False, index=frame.index)
    return frame["Set Type"].fillna("").map(is_warmup).astype(bool)


def exercise_kind(exercise):
    """Return loaded, bodyweight or assisted.

    An optional ``exercise_type`` column in Exercise Master wins; otherwise the
    name and equipment are used, as before.
    """
    declared = str(exercise.get("exercise_type", "") or "").strip().lower()
    if declared in ("loaded", "bodyweight", "assisted"):
        return declared
    name = str(exercise.get("exercise_name", "")).lower()
    if "assisted" in name:
        return "assisted"
    if "bodyweight" in name or str(exercise.get("equipment_type", "")).strip().lower() == "bodyweight":
        return "bodyweight"
    return "loaded"


def format_set(weight, unit, reps, rpe=None):
    label = f"{weight:.1f} {unit} × {int(reps)}"
    if rpe is not None and pd.notna(rpe) and rpe != "":
        label += f" @{float(rpe):g}"
    return label


def valid_log_rows(log):
    return log[log["Data Issues"].map(len).eq(0)] if not log.empty else log


def latest_exercise_record(log, exercise_id, allow_negative=False):
    if log.empty:
        return {}
    records = exercise_records(valid_log_rows(log), exercise_id)
    # Negative assistance weights cannot be used as a non-negative form default.
    if not allow_negative:
        records = records[records["Weight"].ge(0)]
    if records.empty:
        return {}
    return records.sort_values(["Date", "_Row"], kind="stable").iloc[-1].to_dict()


def set_comparison(log, exercise_id, date):
    columns = ["Set", "Previous", "Today"]
    if log.empty:
        return pd.DataFrame(columns=columns)
    records = exercise_records(valid_log_rows(log), exercise_id).sort_values("_Row")
    days = records["Date"].dt.normalize()
    selected_day = pd.Timestamp(date).normalize()
    previous_day = days[days < selected_day].max()
    def labels(mask):
        return [
            format_set(row["Weight"], row.get("Unit", ""), row["Reps"], row.get("RPE"))
            for row in records[mask].to_dict("records")
        ]
    previous, today = labels(days == previous_day), labels(days == selected_day)
    count = max(len(previous), len(today))
    comparison = pd.DataFrame({
        "Set": range(1, count + 1),
        "Previous": previous + ["—"] * (count - len(previous)),
        "Today": today + ["—"] * (count - len(today)),
    })
    comparison.attrs["previous_date"] = previous_day.strftime("%Y/%m/%d") if pd.notna(previous_day) else None
    return comparison


def analysis_records(log, exercise_id, months=None, include_warmups=True):
    if log.empty:
        return log.copy()
    records = exercise_records(valid_log_rows(log), exercise_id).sort_values(["Date", "_Row"])
    if months and not records.empty:
        cutoff = records["Date"].max() - pd.DateOffset(months=months)
        records = records[records["Date"] >= cutoff]
    if not include_warmups:
        records = records[~warmup_mask(records)]
    return records.copy()


def daily_progress(records, column="Estimated 1RM (kg)", aggregation="max"):
    if records.empty:
        return pd.DataFrame(columns=["Date", column])
    # Days without a value (e.g. only failed sets for the estimate) are left out, not plotted as 0.
    values = records.dropna(subset=[column])
    return values.groupby(values["Date"].dt.normalize())[column].agg(aggregation).reset_index()


def history_table(records):
    """Newest workouts first, preserving set order and recorded weight units."""
    columns = ["Date", "Set", "Weight", "Reps", "RPE"]
    if records.empty:
        return pd.DataFrame(columns=columns)
    table = records.sort_values(["Date", "_Row"], kind="stable").copy()
    table["Set"] = table.groupby(table["Date"].dt.normalize()).cumcount() + 1
    table["Weight"] = [
        f"{weight:g} {unit}" for weight, unit in zip(table["Weight"], table["Unit"])
    ]
    table["Reps"] = table["Reps"].astype(int)
    rpe = pd.to_numeric(table.get("RPE", pd.Series(index=table.index, dtype=float)), errors="coerce")
    # Text keeps a missing RPE blank in the compact table instead of showing "None".
    table["RPE"] = [f"{value:g}" if pd.notna(value) else "" for value in rpe]
    return table.sort_values(
        ["Date", "_Row"], ascending=[False, True], kind="stable"
    )[columns].reset_index(drop=True)


def template_exercise_ids(value):
    if pd.isna(value):
        return []
    return [normalize_id(part) for part in str(value).replace(",", "|").split("|") if part.strip()]


def template_exercises(value, exercises):
    """Preserve template order and skip IDs removed from the master."""
    return [key for key in template_exercise_ids(value) if key in exercises]


def next_template_id(existing_ids):
    numbers = [
        int(value[3:]) for value in map(str, existing_ids)
        if value.startswith("TMP") and value[3:].isdigit()
    ]
    return f"TMP{max(numbers, default=0) + 1:03d}"


def column_letter(number):
    result = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        result = chr(65 + remainder) + result
    return result


def exercise_name_formula(log_headers, master_headers):
    """ROW keeps the lookup correct when rows are appended or deleted."""
    log_id = column_letter(log_headers.index("ExerciseID") + 1)
    master_id = column_letter(master_headers.index("exercise_id") + 1)
    master_name = column_letter(master_headers.index("exercise_name") + 1)
    reference = f"INDEX(${log_id}:${log_id},ROW())"
    # IFERROR(VALUE(...),...) accepts numeric IDs stored as text as well.
    key = f"IFERROR(VALUE({reference}),{reference})"
    return (
        f'=IF({reference}="","",IFERROR('
        f"INDEX('Exercise Master'!${master_name}:${master_name},"
        f"MATCH({key},'Exercise Master'!${master_id}:${master_id},0)),"
        f'"Unknown ExerciseID: "&{reference}))'
    )


EDITABLE_LOG_FIELDS = ("Weight", "Unit", "Reps", "RPE", "Set Type", "Memo")
IDENTITY_FIELDS = ("Date", "ExerciseID", "Target")


def comparable_value(value, field):
    if pd.isna(value) or value == "":
        return ""
    if field == "ExerciseID":
        return normalize_id(value)
    if field in ("Weight", "Reps", "RPE"):
        try:
            return float(value)
        except (TypeError, ValueError):
            return str(value)
    if field == "Date":
        try:
            return pd.Timestamp(value)
        except (TypeError, ValueError):
            return str(value)
    # Text as the sheet shows it: a memo read back as the number 5 equals "5".
    return str(value)


def index_log_rows(rows):
    indexed = {}
    for row in rows:
        key = normalize_id(row.get("ID"))
        if not key or key in indexed:
            raise ValueError("Blank or duplicate record ID. Correct Training Log and Reload.")
        indexed[key] = row
    return indexed


def collect_history_changes(original_rows, edited_rows):
    originals = index_log_rows(original_rows)
    edits, deleted_ids = {}, []
    for row in edited_rows:
        key = normalize_id(row["ID"])
        if row.get("Delete", False):
            deleted_ids.append(key)
            continue
        changes = {
            field: row.get(field, "") for field in EDITABLE_LOG_FIELDS
            if comparable_value(row.get(field, ""), field)
            != comparable_value(originals[key].get(field, ""), field)
        }
        if changes:
            edits[key] = changes
    return edits, deleted_ids


def validate_history_rows(rows):
    """Return readable problems in edited rows; deleted rows are not checked."""
    problems = []
    for number, row in enumerate(rows, 1):
        if row.get("Delete", False):
            continue
        label = f"Row {number}"
        weight = pd.to_numeric(pd.Series([row.get("Weight")]), errors="coerce").iloc[0]
        if pd.isna(weight) or not math.isfinite(weight):
            problems.append(f"{label}: Weight must be a number.")
        reps = pd.to_numeric(pd.Series([row.get("Reps")]), errors="coerce").iloc[0]
        if pd.isna(reps) or reps < 0 or reps % 1:
            problems.append(f"{label}: Reps must be a whole number of 0 or more.")
        rpe = row.get("RPE")
        if rpe is not None and rpe != "" and not pd.isna(rpe):
            value = pd.to_numeric(pd.Series([rpe]), errors="coerce").iloc[0]
            if pd.isna(value) or not 1 <= value <= 10:
                problems.append(f"{label}: RPE must be between 1 and 10, or blank.")
    return problems


def template_progress(log, exercise_ids, date):
    """Sets recorded per template exercise on the given day."""
    counts = dict.fromkeys(exercise_ids, 0)
    if log.empty or not exercise_ids:
        return counts
    day = valid_log_rows(log[log["Date"].dt.normalize() == pd.Timestamp(date).normalize()])
    for key, total in day["ExerciseID"].map(normalize_id).value_counts().items():
        if key in counts:
            counts[key] = int(total)
    return counts


def merge_pending_rows(log, pending_rows):
    """Add rows saved by this session that the cached sheet read does not include yet."""
    if not pending_rows:
        return log
    known = set(log["ID"].map(normalize_id)) if "ID" in log else set()
    missing = [row for row in pending_rows if normalize_id(row.get("ID")) not in known]
    if not missing:
        return log
    # sort=False keeps the sheet's column order, then any new columns.
    merged = pd.concat([log, pd.DataFrame(missing)], ignore_index=True, sort=False)
    merged.attrs = dict(log.attrs)
    return merged


def history_update_requests(sheet_id, headers, current_rows, edits, deleted_ids, original_rows):
    """Update only editable cells; retain lookup formulas and all other columns.

    One Sheets batch applies cell edits before deleting rows from bottom to top.
    Row indexes come from the freshly read sheet, not a cached dataframe.
    """
    deleted_ids = {normalize_id(value) for value in deleted_ids}
    edits = {normalize_id(key): value for key, value in edits.items()}
    current = index_log_rows(current_rows)
    originals = index_log_rows(original_rows)
    # Validate the whole operation before building or sending any write requests.
    absent = sorted({field for changes in edits.values() for field in changes if field not in headers})
    if absent:
        raise ValueError(f"Training Log has no {', '.join(absent)} column. Reload before saving.")
    for key in set(edits) | deleted_ids:
        if key not in current or key not in originals:
            raise ValueError(f"Record {key} no longer exists. Reload before saving.")
        fields = set(IDENTITY_FIELDS) | (set(EDITABLE_LOG_FIELDS) if key in deleted_ids else set(edits[key]))
        for field in fields:
            before = originals[key].get(f"Original {field}", originals[key].get(field, ""))
            now = current[key].get(field, "")
            if comparable_value(before, field) != comparable_value(now, field):
                raise ValueError(f"Record {key}: {field} changed in another view. Reload before saving.")
    requests, delete_indexes = [], []
    for row_index, row in enumerate(current_rows, 1):
        key = normalize_id(row.get("ID"))
        if key in deleted_ids:
            delete_indexes.append(row_index)
            continue
        if key not in edits:
            continue
        for field, value in edits[key].items():
            if field not in EDITABLE_LOG_FIELDS:
                raise ValueError(f"Field {field} cannot be edited.")
            if pd.isna(value):
                value = ""
            old_value = row.get(field, "")
            if comparable_value(value, field) == comparable_value(old_value, field):
                continue
            if isinstance(value, Real):
                entered_value = {"numberValue": float(value)}
            else:
                entered_value = {"stringValue": str(value)}
            column_index = headers.index(field)
            requests.append({"updateCells": {
                "range": {"sheetId": sheet_id, "startRowIndex": row_index,
                          "endRowIndex": row_index + 1, "startColumnIndex": column_index,
                          "endColumnIndex": column_index + 1},
                "rows": [{"values": [{"userEnteredValue": entered_value}]}],
                "fields": "userEnteredValue",
            }})
    return requests + delete_row_requests(sheet_id, delete_indexes)


def delete_row_requests(sheet_id, row_indexes):
    """Delete zero-based sheet rows bottom-up so earlier indexes stay valid."""
    return [
        {"deleteDimension": {"range": {
            "sheetId": sheet_id, "dimension": "ROWS",
            "startIndex": row_index, "endIndex": row_index + 1,
        }}}
        for row_index in sorted(set(row_indexes), reverse=True)
    ]


def estimated_1rm(weight_kg, reps):
    """Epley estimate used by every screen. A failed (0-rep) set or an unloaded or
    assisted weight has no estimate (NaN); the set itself is kept."""
    estimate = weight_kg * (1 + reps / 30)
    valid = (weight_kg > 0) & (reps > 0)
    if isinstance(estimate, pd.Series):
        return estimate.where(valid)
    return float(estimate) if valid else math.nan


def same_set_group(set_type):
    """Warm-ups and working sets are counted separately when matching sets."""
    return "warmup" if is_warmup(set_type) else "work"


def previous_matching_set(exercise_log, date, set_type):
    """The previous workout's set at the position today's next set will take.

    exercise_log holds the valid records of one exercise. Returns a record dict or
    None when the previous workout has no set at that position.
    """
    if exercise_log.empty:
        return None
    days = exercise_log["Date"].dt.normalize()
    selected_day = pd.Timestamp(date).normalize()
    previous_day = days[days < selected_day].max()
    if pd.isna(previous_day):
        return None
    group = same_set_group(set_type)
    in_group = warmup_mask(exercise_log) == (group == "warmup")
    done_today = int(((days == selected_day) & in_group).sum())
    previous = exercise_log[(days == previous_day) & in_group].sort_values("_Row", kind="stable")
    if done_today >= len(previous):
        return None
    record = previous.iloc[done_today].to_dict()
    record["Set No."] = done_today + 1
    return record


def e1rm_summary(exercise_log, date):
    """Best estimated 1RM (kg) on the day, on the previous workout and before the day."""
    result = {"day": None, "previous": None, "best_before": None}
    if exercise_log.empty:
        return result
    work = exercise_log[~warmup_mask(exercise_log)]
    # Failed (0-rep) and unloaded sets have no estimate (see estimated_1rm).
    work = work.dropna(subset=["Estimated 1RM (kg)"])
    if work.empty:
        return result
    days = work["Date"].dt.normalize()
    selected_day = pd.Timestamp(date).normalize()
    today = work.loc[days == selected_day, "Estimated 1RM (kg)"]
    before = work[days < selected_day]
    if not today.empty:
        result["day"] = float(today.max())
    if not before.empty:
        previous_day = before["Date"].dt.normalize().max()
        result["previous"] = float(before.loc[before["Date"].dt.normalize() == previous_day, "Estimated 1RM (kg)"].max())
        result["best_before"] = float(before["Estimated 1RM (kg)"].max())
    return result


def personal_records(prior, weight, unit, reps, kind, set_type=""):
    """Messages for a new set compared with earlier working sets of the same exercise.

    prior: valid records of that exercise before this set. Warm-ups and 0-rep sets
    never count. Assisted exercises compare the absolute assistance, as Analysis does.
    """
    if is_warmup(set_type) or reps <= 0:
        return []
    prior = prior[~warmup_mask(prior)]
    prior = prior[prior["Reps"] > 0] if not prior.empty else prior
    if prior.empty:
        return []
    weight_kg = weight * 0.453592 if is_pound_unit(unit) else weight
    shown = f"{weight:g} {unit}"
    assisted = kind == "assisted"
    prior_kg = prior["Weight (kg)"].abs() if assisted else prior["Weight (kg)"]
    load = abs(weight_kg) if assisted else weight_kg
    messages = []
    same_weight = prior[(prior_kg - load).abs() < 0.05]
    if not same_weight.empty:
        best_reps = int(same_weight["Reps"].max())
        if reps > best_reps:
            messages.append(f"First time {reps} reps at {shown} (previous best {best_reps})")
    if assisted:
        if load < prior_kg.min() - 0.05:
            messages.append(f"Least assistance yet: {shown}")
    elif kind == "loaded" and weight_kg > 0:
        if weight_kg > prior["Weight (kg)"].max() + 0.05:
            messages.append(f"Heaviest yet: {shown}")
        best = prior["Estimated 1RM (kg)"].max()
        estimate = estimated_1rm(weight_kg, reps)
        if pd.notna(best) and estimate > best + 0.05:
            messages.append(f"New est. 1RM: {estimate:.1f} kg (previous {best:.1f})")
    return messages


def day_summary(log, date, labels, days_back=7):
    """Working sets per exercise on the day and workout days in the last ``days_back`` days."""
    selected_day = pd.Timestamp(date).normalize()
    if log.empty:
        return {"exercises": [], "sets": 0, "active_days": 0}
    valid = valid_log_rows(log)
    days = valid["Date"].dt.normalize()
    day = valid[days == selected_day]
    day = day[~warmup_mask(day)]
    counts = day.groupby(day["ExerciseID"].map(normalize_id), sort=False).size()
    window = days[(days <= selected_day) & (days > selected_day - pd.Timedelta(days=days_back))]
    return {
        "exercises": [(labels.get(key, key), int(total)) for key, total in counts.items()],
        "sets": int(counts.sum()),
        "active_days": int(window.nunique()),
    }
