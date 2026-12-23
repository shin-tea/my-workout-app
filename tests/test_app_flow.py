"""Run main() end to end with in-memory sheets; Google is never contacted."""
import unittest

from streamlit.testing.v1 import AppTest

APP = '''
import datetime
from types import SimpleNamespace
from unittest import mock
import pandas as pd
import streamlit as st
import main as ui

today = ui.local_today()
headers = ["Date", "ID", "ExerciseID", "Target", "Exercise", "Weight", "Unit", "Reps", "RPE", "Set Type", "Memo"]
master = pd.DataFrame([
    {"exercise_id": 1, "exercise_name": "Bench", "target_muscle_group": "Chest"},
    {"exercise_id": 2, "exercise_name": "Row", "target_muscle_group": "Back"},
    {"exercise_id": 3, "exercise_name": "Assisted Dip", "target_muscle_group": "Chest"},
])
master.attrs["sheet_headers"] = list(master.columns)
constants = pd.DataFrame([
    {"Category": "Unit", "Value": "kg"}, {"Category": "Unit", "Value": "lbs"},
    {"Category": "SetType", "Value": "Main"}, {"Category": "SetType", "Value": "Up"},
])
templates = pd.DataFrame([{"template_id": "TMP001", "template_name": "Push",
                           "exercise_ids": "1|2", "created_at": "", "memo": ""}])
if "sheet_rows" not in st.session_state:
    last_week = (today - datetime.timedelta(days=7)).strftime("%Y/%m/%d")
    st.session_state.sheet_rows = [
        {"Date": last_week, "ID": "a", "ExerciseID": 1, "Target": "Chest", "Exercise": "",
         "Weight": 50, "Unit": "kg", "Reps": 10, "RPE": 8, "Set Type": "Main", "Memo": ""},
        {"Date": last_week, "ID": "b", "ExerciseID": 2, "Target": "Back", "Exercise": "",
         "Weight": 40, "Unit": "kg", "Reps": 12, "RPE": "", "Set Type": "Main", "Memo": ""},
    ]
    st.session_state.reads = 0
    st.session_state.pending = SimpleNamespace(rows=[], lock=__import__("threading").Lock())

class CachedLogLoader:
    """Behaves like the st.cache_data loader: reads the sheet only after clear()."""
    def __call__(self, _spreadsheet):
        if st.session_state.get("cached_rows") is None:
            st.session_state.reads += 1
            st.session_state.cached_rows = [dict(row) for row in st.session_state.sheet_rows]
        frame = pd.DataFrame(st.session_state.cached_rows, columns=headers)
        frame.attrs["sheet_headers"] = headers
        return frame

    def clear(self):
        st.session_state.cached_rows = None

def append_log(spreadsheet, record, log_headers, master_headers):
    row = {header: record.get(header, "") for header in log_headers}
    row["ID"] = f"new-{len(st.session_state.sheet_rows)}"
    st.session_state.sheet_rows.append(row)
    return row

fake_sheets = SimpleNamespace(append_log=append_log, clear_sheet_cache=lambda: None)
with mock.patch.object(ui, "init_connection", lambda: object()), \\
        mock.patch.object(ui, "load_log", CachedLogLoader()), \\
        mock.patch.object(ui, "load_reference_data", lambda _s: (master, constants, templates)), \\
        mock.patch.object(ui, "pending_store", lambda: st.session_state.pending), \\
        mock.patch.object(ui, "cached_prepare_log", ui.prepare_log), \\
        mock.patch.object(ui, "sheets", fake_sheets):
    ui.main()
'''


class AppFlowTests(unittest.TestCase):
    def run_app(self, app=None):
        app = (app or AppTest.from_string(APP, default_timeout=30)).run()
        self.assertFalse(app.exception, [error.message for error in app.exception])
        return app

    def keys(self, app, kind):
        return {element.key for element in getattr(app, kind)}

    def test_only_open_screen_is_rendered(self):
        app = self.run_app()
        self.assertIn("log_ex_select_normal", self.keys(app, "selectbox"))
        self.assertNotIn("analysis_display", self.keys(app, "radio"))
        self.assertNotIn("history_month", self.keys(app, "selectbox"))
        app.session_state["screen"] = "History"
        app = self.run_app(app)
        self.assertIn("history_month", self.keys(app, "selectbox"))
        self.assertNotIn("log_ex_select_normal", self.keys(app, "selectbox"))

    def test_add_set_with_rpe_shows_it_without_rereading_and_resets_inputs(self):
        app = self.run_app()
        app.selectbox(key="log_ex_select_normal").select("1")
        app = self.run_app(app)
        self.assertEqual(app.number_input(key="weight_1").value, 50)
        reads = app.session_state["reads"]
        app.number_input(key="weight_1").set_value(52.5)
        app.button_group(key="rpe_1").set_value(8.5)
        app.text_input(key="memo_1").input("felt good")
        app.button(key="FormSubmitter:log_form-Add Set").click()
        app = self.run_app(app)
        saved = app.session_state["sheet_rows"][-1]
        self.assertEqual((saved["Weight"], saved["Reps"], saved["RPE"], saved["Memo"]), (52.5, 10, 8.5, "felt good"))
        # The new set comes from the pending rows: Training Log was not read again.
        self.assertEqual(app.session_state["reads"], reads)
        self.assertEqual([row["ID"] for row in app.session_state["pending"].rows], [saved["ID"]])
        comparison = app.dataframe[0].value
        self.assertEqual(comparison["Today"].tolist(), ["52.5 kg × 10 @8.5"])
        self.assertEqual(comparison["Previous"].tolist(), ["50.0 kg × 10 @8"])
        self.assertIsNone(app.button_group(key="rpe_1").value)
        self.assertEqual(app.text_input(key="memo_1").value, "")
        self.assertEqual(app.number_input(key="weight_1").value, 52.5)

    def test_template_progress_and_next_button(self):
        app = self.run_app()
        app.selectbox(key="template_selector").select("TMP001")
        app = self.run_app(app)
        exercise = app.selectbox(key="log_template_exercise_TMP001")
        self.assertEqual(exercise.value, "1")
        self.assertIn("0/2 done", exercise.label)
        app.button(key="next_exercise").click()
        app = self.run_app(app)
        self.assertEqual(app.selectbox(key="log_template_exercise_TMP001").value, "2")

    def test_analysis_follows_log_exercise_after_switching_screen(self):
        app = self.run_app()
        app.selectbox(key="log_ex_select_normal").select("2")
        app = self.run_app(app)
        app.session_state["screen"] = "Analysis"
        app = self.run_app(app)
        self.assertTrue(any("Row" in markdown.value for markdown in app.markdown))
        self.assertEqual(app.dataframe[0].value["Weight"].tolist(), ["40 kg"])
        # Back on Log, the chosen exercise is still selected.
        app.session_state["screen"] = "Log"
        app = self.run_app(app)
        self.assertEqual(app.selectbox(key="log_ex_select_normal").value, "2")

    def test_assisted_exercise_accepts_negative_weight(self):
        app = self.run_app()
        app.selectbox(key="log_ex_select_normal").select("1")
        app = self.run_app(app)
        self.assertTrue(app.number_input(key="weight_1").proto.has_min)
        app.selectbox(key="log_ex_select_normal").select("3")
        app = self.run_app(app)
        self.assertFalse(app.number_input(key="weight_3").proto.has_min)


if __name__ == "__main__":
    unittest.main()


class PendingRowTests(unittest.TestCase):
    def test_reread_drops_rows_saved_before_it_and_keeps_rows_added_during_it(self):
        import threading
        from types import SimpleNamespace
        import main as ui
        store = SimpleNamespace(rows=[{"ID": "saved-before-read"}], lock=threading.Lock())

        def read():
            # Another session appends while the sheet is being read.
            with store.lock:
                store.rows.append({"ID": "added-during-read"})
            return "log"

        self.assertEqual(ui.read_and_prune(read, store), "log")
        self.assertEqual(store.rows, [{"ID": "added-during-read"}])

    def test_deleted_row_does_not_come_back_after_cache_expiry(self):
        import pandas as pd
        import main as ui
        from workout_data import merge_pending_rows
        import threading
        from types import SimpleNamespace
        store = SimpleNamespace(rows=[{"ID": "x", "Weight": 60}], lock=threading.Lock())
        # The row was deleted in the sheet; the TTL re-read no longer contains it.
        fresh = ui.read_and_prune(lambda: pd.DataFrame({"ID": ["a"], "Weight": [50]}), store)
        self.assertEqual(merge_pending_rows(fresh, store.rows)["ID"].tolist(), ["a"])

    def test_confirmation_line_names_date_exercise_set_and_load(self):
        import pandas as pd
        import main as ui
        row = {"Date": pd.Timestamp("2026-12-23"), "Exercise": "Bench", "Set No.": 2,
               "Weight": 60.0, "Unit": "kg", "Reps": 8, "RPE": 8.5}
        self.assertEqual(ui.describe_set(row), "2026/12/23 · Bench · set 2 · 60.0 kg × 8 @8.5")


class TemplateHelperTests(unittest.TestCase):
    def test_duplicate_names_get_the_id_only_when_needed(self):
        import main as ui
        labels = ui.template_labels({
            "TMP001": {"template_name": "Push"}, "TMP002": {"template_name": "Push"},
            "TMP003": {"template_name": "Legs"},
        })
        self.assertEqual(labels, {"TMP001": "Push (ID TMP001)", "TMP002": "Push (ID TMP002)", "TMP003": "Legs"})

    def test_missing_exercise_ids_return_to_their_original_positions(self):
        import main as ui
        self.assertEqual(ui.keep_missing_ids(["1", "3"], ["1", "40", "3", "41"], ["40", "41"]),
                         ["1", "40", "3", "41"])
        self.assertEqual(ui.keep_missing_ids([], ["40"], ["40"]), ["40"])

    def test_templates_are_off_without_sheet_or_key_columns(self):
        import pandas as pd
        import main as ui
        missing = pd.DataFrame(columns=["template_id", "template_name", "exercise_ids"])
        missing.attrs["missing_sheet"] = True
        self.assertFalse(ui.templates_available(missing))
        self.assertEqual(ui.template_map(missing), {})
        self.assertFalse(ui.templates_available(pd.DataFrame(columns=["template_id"])))
        self.assertTrue(ui.templates_available(pd.DataFrame(columns=["template_id", "template_name", "exercise_ids"])))


class HistoryScreenTests(unittest.TestCase):
    APP = APP.replace(
        '    {"exercise_id": 3, "exercise_name": "Assisted Dip", "target_muscle_group": "Chest"},',
        '    {"exercise_id": 3, "exercise_name": "Assisted Dip", "target_muscle_group": "Chest"},\n'
        '    {"exercise_id": 4, "exercise_name": "Row", "target_muscle_group": "Back"},',
    ).replace(
        '         "Weight": 40, "Unit": "kg", "Reps": 12, "RPE": "", "Set Type": "Main", "Memo": ""},\n    ]',
        '         "Weight": 40, "Unit": "kg", "Reps": 12, "RPE": "", "Set Type": "Main", "Memo": ""},\n'
        '        {"Date": last_week, "ID": "c", "ExerciseID": 4, "Target": "Back", "Exercise": "",\n'
        '         "Weight": 45, "Unit": "kg", "Reps": 10, "RPE": 9, "Set Type": "Main", "Memo": 5},\n    ]',
    )

    def test_same_name_exercises_are_kept_apart_by_id(self):
        self.assertIn('"exercise_id": 4', self.APP)
        app = AppTest.from_string(self.APP, default_timeout=30).run()
        app.session_state["screen"] = "History"
        app.run()
        self.assertFalse(app.exception, [error.message for error in app.exception])
        selector = next(item for item in app.selectbox if item.label == "Exercise")
        self.assertEqual(selector.options, ["Bench", "Row (ID 2)", "Row (ID 4)", "All exercises"])
        selector.select("4").run()
        self.assertFalse(app.exception)
        # The editor renders (a numeric memo used to raise here) under the exercise heading.
        self.assertTrue(any(markdown.value.startswith("**Row (ID 4)**") for markdown in app.markdown))

    def test_log_menu_tells_same_name_exercises_apart(self):
        app = AppTest.from_string(self.APP, default_timeout=30).run()
        self.assertFalse(app.exception)
        menu = app.selectbox(key="log_ex_select_normal")
        self.assertIn("Row (ID 2)", menu.options)
        self.assertIn("Row (ID 4)", menu.options)
        self.assertIn("Bench", menu.options)

    def test_display_text_is_uniform(self):
        import main as ui
        self.assertEqual([ui.display_text(value) for value in (8.5, 8.0, float("nan"), "", None, 5, "easy")],
                         ["8.5", "8", "", "", "", "5", "easy"])


FEATURE_APP = APP.replace(
    '         "Weight": 50, "Unit": "kg", "Reps": 10, "RPE": 8, "Set Type": "Main", "Memo": ""},',
    '         "Weight": 50, "Unit": "kg", "Reps": 10, "RPE": 8, "Set Type": "Main", "Memo": ""},\n'
    '        {"Date": last_week, "ID": "a2", "ExerciseID": 1, "Target": "Chest", "Exercise": "",\n'
    '         "Weight": 55, "Unit": "kg", "Reps": 8, "RPE": "", "Set Type": "Main", "Memo": ""},',
).replace(
    'fake_sheets = SimpleNamespace(append_log=append_log, clear_sheet_cache=lambda: None)',
    'def save_history(spreadsheet, edits, deleted_ids, originals):\n'
    '    st.session_state.history_saves = st.session_state.get("history_saves", []) + [(edits, deleted_ids)]\n'
    'fake_sheets = SimpleNamespace(append_log=append_log, save_history=save_history, clear_sheet_cache=lambda: None)',
)


class LogFeatureTests(unittest.TestCase):
    def run_app(self, app=None):
        app = (app or AppTest.from_string(FEATURE_APP, default_timeout=30)).run()
        self.assertFalse(app.exception, [error.message for error in app.exception])
        return app

    def bench_app(self):
        app = self.run_app()
        app.selectbox(key="log_ex_select_normal").select("1")
        return self.run_app(app)

    def add_set(self, app, weight, reps):
        app.number_input(key="weight_1").set_value(weight)
        app.number_input(key="reps_1").set_value(reps)
        app.button(key="FormSubmitter:log_form-Add Set").click()
        return self.run_app(app)

    def test_same_set_as_last_time_fills_weight_and_reps(self):
        app = self.bench_app()
        self.assertIn("(set 1): 50.0 kg × 10", app.button(key="use_previous_set").label)
        app = self.add_set(app, 52.5, 10)
        recall = app.button(key="use_previous_set")
        self.assertIn("(set 2): 55.0 kg × 8", recall.label)
        recall.click()
        app = self.run_app(app)
        self.assertEqual((app.number_input(key="weight_1").value, app.number_input(key="reps_1").value), (55.0, 8))
        app = self.add_set(app, 55.0, 8)
        # Last time had two working sets: nothing to recall for a third.
        self.assertNotIn("use_previous_set", {button.key for button in app.button})

    def test_after_saving_rest_timer_edit_link_records_and_1rm_appear(self):
        app = self.bench_app()
        self.assertFalse(app.get("iframe"))
        self.assertNotIn("edit_last_set", {button.key for button in app.button})
        app = self.add_set(app, 52.5, 10)
        self.assertTrue(app.get("iframe"))
        self.assertIn("52.5 kg × 10", app.button(key="edit_last_set").label)
        toasts = [toast.value for toast in app.toast]
        # 55 kg was lifted last week, so 52.5 kg is not the heaviest; the estimate is a record.
        self.assertIn("New est. 1RM: 70.0 kg (previous 69.7)", toasts)
        self.assertFalse(any(text.startswith("Heaviest") for text in toasts))
        captions = [caption.value for caption in app.caption]
        self.assertIn("Est. 1RM (kg): today 70.0 · previous 69.7 · best 69.7", captions)
        self.assertTrue(any(text.startswith("Today: 1 exercise · 1 working set ·") for text in
                            [expander.label for expander in app.expander]))

    def test_edit_last_set_offers_the_saved_set(self):
        app = self.add_set(self.bench_app(), 52.5, 10)
        app.button(key="edit_last_set").click()
        app = self.run_app(app)
        self.assertEqual(app.number_input(key="edit_last_weight").value, 52.5)
        self.assertEqual(app.number_input(key="edit_last_reps").value, 10)

    def test_rpe_and_memo_share_one_collapsed_row(self):
        app = self.bench_app()
        self.assertIn("RPE / Memo", [item.label for item in app.expander])
        self.assertIsNone(app.button_group(key="rpe_1").value)
        self.assertEqual(app.text_input(key="memo_1").value, "")


EDIT_DIALOG_APP = """
from types import SimpleNamespace
import pandas as pd
import streamlit as st
import main as ui
row = {"ID": "new-1", "Date": pd.Timestamp("2026-12-23"), "ExerciseID": "1", "Target": "Chest",
       "Exercise": "Bench", "Set No.": 1, "Weight": 52.5, "Unit": "kg", "Reps": 10, "RPE": 8.5,
       "Set Type": "Main", "Memo": "", "Original Date": "2026/12/23", "Original Weight": 52.5,
       "Original Reps": 10, "Original RPE": 8.5}
def save_history(spreadsheet, edits, deleted_ids, originals):
    st.session_state["history_saves"] = st.session_state.get("history_saves", []) + [(edits, deleted_ids)]
# Assigned, not patched in a with-block: a click inside the dialog re-runs only the
# dialog function, after this script has finished. The test restores both in tearDown.
ui.sheets = SimpleNamespace(save_history=save_history)
ui.clear_log_cache = lambda: None
ui.edit_last_set(None, row, ["kg", "lbs"], ["", "Main", "Up"])
"""


class EditLastSetDialogTests(unittest.TestCase):
    def setUp(self):
        import main as ui
        self.originals = (ui.sheets, ui.clear_log_cache)

    def tearDown(self):
        import main as ui
        ui.sheets, ui.clear_log_cache = self.originals

    def run_dialog(self, change, script=EDIT_DIALOG_APP):
        app = AppTest.from_string(script, default_timeout=30).run()
        self.assertFalse(app.exception, [error.message for error in app.exception])
        change(app)
        app.button(key="edit_last_save").click().run()
        self.assertFalse(app.exception, [error.message for error in app.exception])
        return app.session_state["history_saves"]

    def test_saves_only_the_changed_field(self):
        saves = self.run_dialog(lambda app: app.number_input(key="edit_last_weight").set_value(53.0))
        self.assertEqual(saves, [({"new-1": {"Weight": 53.0}}, [])])

    def test_delete_checkbox_deletes_the_set(self):
        saves = self.run_dialog(lambda app: app.checkbox(key="edit_last_delete").check())
        self.assertEqual(saves, [({}, ["new-1"])])


class ReviewFixTests(unittest.TestCase):
    def test_deleted_template_falls_back_to_the_plain_exercise_menu(self):
        script = """
import pandas as pd
import streamlit as st
import main as ui
st.session_state["template_selector"] = "TMP001"
st.session_state["log_template_exercise_TMP001"] = "old"
st.session_state["log_ex_select_normal"] = "current"
st.write(ui.current_log_exercise(pd.DataFrame(columns=["template_id", "template_name", "exercise_ids"])))
"""
        app = AppTest.from_string(script).run()
        self.assertEqual(app.markdown[0].value, "current")

    def test_invalid_time_zone_falls_back_without_crashing(self):
        import datetime
        import main as ui
        for name in ("/etc/passwd", "../x", "Not/AZone"):
            self.assertEqual(ui.app_zone(name).utcoffset(None), datetime.timedelta(hours=9))


class ReviewRoundThreeAppTests(unittest.TestCase):
    def run_app(self, script):
        app = AppTest.from_string(script, default_timeout=30).run()
        self.assertFalse(app.exception, [error.message for error in app.exception])
        return app

    def test_log_without_rpe_and_memo_columns_hides_those_inputs(self):
        script = APP.replace(
            'headers = ["Date", "ID", "ExerciseID", "Target", "Exercise", "Weight", "Unit", "Reps", "RPE", "Set Type", "Memo"]',
            'headers = ["Date", "ID", "ExerciseID", "Target", "Exercise", "Weight", "Unit", "Reps", "Set Type"]',
        )
        app = self.run_app(script)
        keys = {element.key for element in app.button_group} | {element.key for element in app.text_input}
        self.assertFalse({key for key in keys if key and key.startswith(("rpe_", "memo_"))})
        self.assertIn("Training Log has no Memo, RPE column: not recorded.", [caption.value for caption in app.caption])
        app.session_state["screen"] = "History"
        app.run()
        self.assertFalse(app.exception, [error.message for error in app.exception])

    def test_failed_save_shows_no_record_notice(self):
        script = FEATURE_APP.replace(
            'def append_log(spreadsheet, record, log_headers, master_headers):',
            'def append_log(spreadsheet, record, log_headers, master_headers):\n    raise ConnectionError("offline")',
        )
        app = self.run_app(script)
        app.selectbox(key="log_ex_select_normal").select("1").run()
        app.number_input(key="weight_1").set_value(80.0)
        app.button(key="FormSubmitter:log_form-Add Set").click().run()
        self.assertIn("Save failed: offline", [error.value for error in app.error])
        app.run()
        self.assertEqual([toast.value for toast in app.toast], [])


class EditDialogKeepsValuesTests(EditLastSetDialogTests):
    test_saves_only_the_changed_field = None
    test_delete_checkbox_deletes_the_set = None

    def test_with_current_adds_only_a_missing_value(self):
        import main as ui
        self.assertEqual(ui.with_current([6.0, 7.0], 5.5), [6.0, 7.0, 5.5])
        self.assertEqual(ui.with_current(["kg"], "kg"), ["kg"])
        self.assertEqual(ui.with_current(["kg"], None), ["kg"])

    def test_rpe_5_5_and_unknown_unit_are_kept(self):
        script = EDIT_DIALOG_APP.replace('"RPE": 8.5,', '"RPE": 5.5,').replace('"Unit": "kg",', '"Unit": "plates",')
        saves = self.run_dialog(lambda app: app.text_input(key="edit_last_memo").input("felt easy"), script)
        self.assertEqual(saves, [({"new-1": {"Memo": "felt easy"}}, [])])


class ReviewRoundFourAppTests(EditLastSetDialogTests):
    test_saves_only_the_changed_field = None
    test_delete_checkbox_deletes_the_set = None

    def test_edit_last_set_hides_columns_the_sheet_lacks(self):
        script = EDIT_DIALOG_APP.replace(
            'ui.edit_last_set(None, row, ["kg", "lbs"], ["", "Main", "Up"])',
            'ui.edit_last_set(None, row, ["kg", "lbs"], ["", "Main", "Up"], ["RPE", "Unit"])',
        )
        app = AppTest.from_string(script, default_timeout=30).run()
        self.assertFalse(app.exception, [error.message for error in app.exception])
        self.assertFalse([group for group in app.button_group if group.key == "edit_last_rpe"])
        self.assertEqual([box.key for box in app.selectbox], ["edit_last_type"])
        saves = self.run_dialog(lambda app: app.text_input(key="edit_last_memo").input("ok"), script)
        self.assertEqual(saves, [({"new-1": {"Memo": "ok"}}, [])])

    def test_history_rpe_is_blank_text_and_converts_back(self):
        import math
        import main as ui
        self.assertEqual([ui.rpe_label(value) for value in (8.5, 9.0, float("nan"), "")], ["8.5", "9", " ", " "])
        self.assertEqual(ui.rpe_value("8.5"), 8.5)
        self.assertTrue(all(math.isnan(ui.rpe_value(label)) for label in ("", " ", None)))

    def test_history_rpe_range_and_unit_in_heading(self):
        import main as ui
        self.assertEqual((ui.HISTORY_RPE_OPTIONS[0], ui.HISTORY_RPE_OPTIONS[-1], len(ui.HISTORY_RPE_OPTIONS)), (1.0, 10.0, 19))
        self.assertIn(5.5, ui.HISTORY_RPE_OPTIONS)
        app = AppTest.from_string(HistoryScreenTests.APP, default_timeout=30).run()
        app.session_state["screen"] = "History"
        app.run()
        self.assertFalse(app.exception, [error.message for error in app.exception])
        headings = [markdown.value for markdown in app.markdown if markdown.value.startswith("**")]
        self.assertTrue(any(value.endswith("· kg") for value in headings), headings)

    def test_history_unit_column_keeps_every_unit_on_a_kg_only_day(self):
        script = HistoryScreenTests.APP.replace(
            '        mock.patch.object(ui, "sheets", fake_sheets):\n    ui.main()',
            '        mock.patch.object(ui, "sheets", fake_sheets), \\\n'
            '        mock.patch.object(ui, "history_columns", wraps=ui.history_columns) as spy:\n'
            '    ui.main()\n'
            '    st.session_state["unit_options"] = [call.args[0] for call in spy.call_args_list]',
        )
        self.assertIn("as spy", script)
        app = AppTest.from_string(script, default_timeout=30).run()
        app.session_state["screen"] = "History"
        app.run()
        self.assertFalse(app.exception, [error.message for error in app.exception])
        self.assertEqual(app.session_state["unit_options"], [["kg", "lbs"]])
