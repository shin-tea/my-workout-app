"""Read and write workout sheets. This module does not render UI."""

from functools import lru_cache, wraps
from threading import RLock
from uuid import uuid4

import pandas as pd

from workout_data import (
    column_letter,
    delete_row_requests,
    exercise_name_formula,
    history_update_requests,
    next_template_id,
    normalize_id,
    template_exercise_ids,
)

TRAINING_LOG = "Training Log"
EXERCISE_MASTER = "Exercise Master"
CONSTANTS = "Constants"
TEMPLATE_MASTER = "Template Master"
TEMPLATE_HEADERS = ["template_id", "template_name", "exercise_ids", "created_at", "memo"]
WRITE_LOCK = RLock()


def serialized_write(function):
    """Keep read/check/write sequences together across sessions in this server."""
    @wraps(function)
    def write(*args, **kwargs):
        with WRITE_LOCK:
            return function(*args, **kwargs)
    return write


def connect(settings):
    # Keep authentication dependencies out of offline data and persistence tests.
    import gspread
    from google.oauth2.service_account import Credentials

    credentials = {key: value for key, value in settings.items() if key != "spreadsheet"}
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    client = gspread.authorize(Credentials.from_service_account_info(credentials, scopes=scopes))
    return client.open_by_url(settings["spreadsheet"])


@lru_cache(maxsize=8)
def worksheet_map(spreadsheet):
    """One metadata request lists every sheet; the handles are reused until Reload."""
    return {sheet.title: sheet for sheet in spreadsheet.worksheets()}


def get_worksheet(spreadsheet, title):
    """Worksheet handles contain metadata; fetching their values stays uncached."""
    try:
        return worksheet_map(spreadsheet)[title]
    except KeyError:
        raise ValueError(f"Sheet '{title}' not found. Check the spreadsheet, then Reload.") from None


def clear_sheet_cache():
    worksheet_map.cache_clear()


def read_records(sheet):
    """Cells as the sheet shows them: text such as a memo "001" stays "001".

    Numbers are parsed by workout_data (Weight, Reps, RPE, IDs), not by gspread.
    """
    records = sheet.get_all_records(numericise_ignore=["all"])
    headers = list(records[0]) if records else sheet.row_values(1)
    return headers, records


def read_table(sheet):
    headers, records = read_records(sheet)
    frame = pd.DataFrame(records, columns=headers)
    frame.attrs["sheet_headers"] = headers
    return frame


def read_log(spreadsheet):
    return read_table(get_worksheet(spreadsheet, TRAINING_LOG))


def quoted_sheet_range(title):
    return "'" + title.replace("'", "''") + "'"


def table_from_values(rows):
    """Build the same table as read_table from one sheet's raw values: rows padded to
    equal length, the first row as headers, cells kept as text like read_records."""
    rows = [list(row) for row in rows if row is not None]
    if not rows or rows == [[]]:
        headers, records = [], []
    else:
        width = max(len(row) for row in rows)
        rows = [row + [""] * (width - len(row)) for row in rows]
        headers = rows[0]
        duplicates = sorted({header for header in headers if headers.count(header) > 1})
        if duplicates:
            raise ValueError(f"The header row contains duplicates: {duplicates}")
        records = [dict(zip(headers, row)) for row in rows[1:]]
    frame = pd.DataFrame(records, columns=headers)
    frame.attrs["sheet_headers"] = headers
    return frame


def read_reference_data(spreadsheet):
    """Read Exercise Master, Constants and Template Master in one values request.

    Read only: the sheets are never created or given new columns here. Without a
    Template Master sheet the templates frame is empty and marked ``missing_sheet``,
    so the UI can turn templates off instead of changing the file.
    """
    worksheets = worksheet_map(spreadsheet)
    for title in (EXERCISE_MASTER, CONSTANTS):
        if title not in worksheets:
            raise ValueError(f"Sheet '{title}' not found. Check the spreadsheet, then Reload.")
    titles = [EXERCISE_MASTER, CONSTANTS] + ([TEMPLATE_MASTER] if TEMPLATE_MASTER in worksheets else [])
    response = spreadsheet.values_batch_get([quoted_sheet_range(title) for title in titles])
    tables = [table_from_values(value_range.get("values", [])) for value_range in response["valueRanges"]]
    if len(tables) == 2:
        template_table = pd.DataFrame(columns=TEMPLATE_HEADERS)
        template_table.attrs.update(sheet_headers=[], missing_sheet=True)
        tables.append(template_table)
    return tuple(tables)


def read_data(spreadsheet):
    """Read all four tables for offline callers; the UI caches them separately."""
    return (read_log(spreadsheet), *read_reference_data(spreadsheet))


@serialized_write
def append_log(spreadsheet, record, log_headers=None, master_headers=None):
    sheet = get_worksheet(spreadsheet, TRAINING_LOG)
    if log_headers is None:
        log_headers = sheet.row_values(1)
    if master_headers is None:
        master_headers = get_worksheet(spreadsheet, EXERCISE_MASTER).row_values(1)
    record = {**record, "ID": str(uuid4())}
    formula = exercise_name_formula(log_headers, master_headers)
    cells = [
        formula if header == "Exercise" else literal_text(header, record.get(header, ""))
        for header in log_headers
    ]
    sheet.append_row(cells, value_input_option="USER_ENTERED")
    # The saved row, as a sheet read would return it, so the UI can show it without re-reading.
    return {header: record.get(header, "") for header in log_headers}


FORMULA_PREFIXES = ("=", "+", "-", "@")
# Free-text columns are always stored as typed. USER_ENTERED would otherwise turn
# "001" into 1, "1/2" into a date or "TRUE" into a boolean, so the row read back would
# differ from the one shown after saving and a later History edit would see a conflict.
TEXT_COLUMNS = ("Memo", "Set Type", "Unit", "Target", "template_name", "memo")


def literal_text(header, value):
    """USER_ENTERED is needed for dates, numbers and the name formula. A leading
    apostrophe stores text as typed; Sheets does not show or return it."""
    if not isinstance(value, str) or value == "":
        return value
    if header in TEXT_COLUMNS or value.startswith(FORMULA_PREFIXES) and header not in PARSED_FIELDS:
        return "'" + value
    return value


PARSED_FIELDS = ("Date", "created_at")


@serialized_write
def save_history(spreadsheet, edits, deleted_ids, original_rows):
    sheet = get_worksheet(spreadsheet, TRAINING_LOG)
    headers, current_rows = read_records(sheet)
    requests = history_update_requests(
        sheet.id, headers, current_rows, edits, deleted_ids, original_rows
    )
    if requests:
        spreadsheet.batch_update({"requests": requests})


TEMPLATE_COMPARED_FIELDS = ("template_name", "exercise_ids", "created_at", "memo")


def comparable_cell(field, value):
    """Exact text, except exercise ID lists, where 27 and "27" are the same ID."""
    if field == "exercise_ids":
        return template_exercise_ids(value)
    return "" if pd.isna(value) else str(value)


def same_record(expected, current, fields):
    """Compare the values shown to the user with the sheet's current values.

    A compared column that was shown but is now missing counts as a change.
    """
    for field in fields:
        if field not in expected:
            continue
        if field not in current:
            return False
        if comparable_cell(field, expected[field]) != comparable_cell(field, current[field]):
            return False
    return True


@serialized_write
def update_record(sheet, key_column, record_id, changes, expected=None, compared=()):
    """Read current row positions and update only the requested cells.

    With ``expected``, the row must still hold the values that were displayed;
    otherwise nothing is written. A field without a sheet column stops the save.
    """
    headers, records = read_records(sheet)
    for row_number, row in enumerate(records, 2):
        if normalize_id(row[key_column]) == normalize_id(record_id):
            if expected is not None and not same_record(expected, row, compared):
                raise ValueError(f"Record {record_id} was changed in another view. Reload and try again.")
            missing = [field for field in changes if field not in headers]
            if missing:
                raise ValueError(f"Column(s) {', '.join(missing)} not found. Reload and try again.")
            updates = [
                {"range": f"{column_letter(headers.index(field) + 1)}{row_number}",
                 "values": [[value]]}
                for field, value in changes.items()
            ]
            if updates:
                sheet.batch_update(updates, value_input_option="RAW")
            return
    raise ValueError(f"Record {record_id} no longer exists. Reload and try again.")


def save_description(spreadsheet, exercise_id, description):
    update_record(
        get_worksheet(spreadsheet, EXERCISE_MASTER), "exercise_id", exercise_id,
        {"description": description},
    )


@serialized_write
def save_template(spreadsheet, record, template_id=None, expected=None):
    """Template IDs keep the existing TMPnnn format. An update with ``expected``
    stops if the template was edited, or deleted and its ID reused, meanwhile."""
    sheet = get_worksheet(spreadsheet, TEMPLATE_MASTER)
    if template_id is not None:
        update_record(sheet, "template_id", template_id, record, expected, TEMPLATE_COMPARED_FIELDS)
        return
    headers, records = read_records(sheet)
    record = {**record, "template_id": next_template_id(row["template_id"] for row in records)}
    sheet.append_row(
        [literal_text(header, record.get(header, "")) for header in headers],
        value_input_option="USER_ENTERED",
    )


@serialized_write
def delete_templates(spreadsheet, template_ids, expected_rows=None):
    """Delete in one batch; with ``expected_rows`` (ID -> displayed row) nothing is
    deleted if any selected template changed since it was shown."""
    sheet = get_worksheet(spreadsheet, TEMPLATE_MASTER)
    selected = {normalize_id(value) for value in template_ids}
    expected = {normalize_id(key): row for key, row in (expected_rows or {}).items()}
    indexes = []
    for index, row in enumerate(sheet.get_all_records(numericise_ignore=["all"]), 1):
        key = normalize_id(row["template_id"])
        if key not in selected:
            continue
        if key in expected and not same_record(expected[key], row, TEMPLATE_COMPARED_FIELDS):
            raise ValueError(f"Template {key} was changed in another view. Reload and try again.")
        indexes.append(index)
    requests = delete_row_requests(sheet.id, indexes)
    if requests:
        spreadsheet.batch_update({"requests": requests})
