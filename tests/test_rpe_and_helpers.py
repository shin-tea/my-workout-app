"""RPE handling, history validation and Log helpers, without Streamlit or Google access."""
import datetime
import unittest

import pandas as pd

from workout_data import (
    analysis_records, collect_history_changes, exercise_kind, history_update_requests,
    merge_pending_rows, prepare_log, set_comparison, template_progress,
    validate_history_rows,
)

HEADERS = ['ID', 'Date', 'ExerciseID', 'Target', 'Exercise', 'Weight',
           'Unit', 'Reps', 'RPE', 'Set Type', 'Memo']
MASTER = pd.DataFrame([
    {'exercise_id': 27, 'exercise_name': 'Row'},
    {'exercise_id': 28, 'exercise_name': 'Bench'},
])


def sheet_row(**values):
    row = {'ID': 'r1', 'Date': '2026/01/10', 'ExerciseID': 27, 'Target': 'Back',
           'Exercise': 'Row', 'Weight': 60, 'Unit': 'kg', 'Reps': 8, 'RPE': '',
           'Set Type': 'Main', 'Memo': ''}
    row.update(values)
    return row


class RpeTests(unittest.TestCase):
    def test_rpe_is_numeric_blank_or_invalid_becomes_missing(self):
        raw = pd.DataFrame([
            sheet_row(ID='a', RPE=''), sheet_row(ID='b', RPE=8.5),
            sheet_row(ID='c', RPE='9'), sheet_row(ID='d', RPE=11), sheet_row(ID='e', RPE='hard'),
        ])
        log = prepare_log(raw, MASTER)
        self.assertEqual(log['RPE'].dtype.kind, 'f')
        self.assertEqual(log['RPE'].tolist()[1:3], [8.5, 9.0])
        self.assertTrue(log['RPE'].iloc[[0, 3, 4]].isna().all())
        # Invalid RPE never excludes a set from analysis.
        self.assertTrue(log['Data Issues'].map(len).eq(0).all())
        self.assertEqual(log['Original RPE'].tolist(), ['', 8.5, '9', 11, 'hard'])

    def test_invalid_sheet_rpe_can_be_corrected_without_false_conflict(self):
        raw = pd.DataFrame([sheet_row(RPE=11)])
        prepared = prepare_log(raw, MASTER).to_dict('records')
        edited = [dict(prepared[0], RPE=8.0)]
        edits, deleted = collect_history_changes(prepared, edited)
        self.assertEqual(edits, {'r1': {'RPE': 8.0}})
        requests = history_update_requests(1, HEADERS, raw.to_dict('records'), edits, deleted, prepared)
        cell = requests[0]['updateCells']
        self.assertEqual(cell['range']['startColumnIndex'], HEADERS.index('RPE'))
        self.assertEqual(cell['rows'][0]['values'][0]['userEnteredValue'], {'numberValue': 8.0})

    def test_row_with_invalid_sheet_rpe_can_be_deleted(self):
        raw = pd.DataFrame([sheet_row(RPE='hard')])
        prepared = prepare_log(raw, MASTER).to_dict('records')
        requests = history_update_requests(1, HEADERS, raw.to_dict('records'), {}, ['r1'], prepared)
        self.assertEqual([r['deleteDimension']['range']['startIndex'] for r in requests], [1])

    def test_rpe_changed_in_sheet_is_still_a_conflict(self):
        raw = pd.DataFrame([sheet_row(RPE=11)])
        prepared = prepare_log(raw, MASTER).to_dict('records')
        current = [sheet_row(RPE=9)]
        with self.assertRaisesRegex(ValueError, 'RPE changed'):
            history_update_requests(1, HEADERS, current, {'r1': {'RPE': 8.0}}, [], prepared)
        with self.assertRaisesRegex(ValueError, 'RPE changed'):
            history_update_requests(1, HEADERS, current, {}, ['r1'], prepared)

    def test_unedited_missing_rpe_is_not_reported_as_a_change(self):
        prepared = prepare_log(pd.DataFrame([sheet_row(RPE='')]), MASTER).to_dict('records')
        self.assertEqual(collect_history_changes(prepared, [dict(prepared[0])]), ({}, []))

    def test_comparison_shows_rpe_only_when_recorded(self):
        log = prepare_log(pd.DataFrame([
            sheet_row(ID='p', Date='2026/01/08', RPE=8),
            sheet_row(ID='t1', Date='2026/01/10', Weight=62.5, RPE=8.5),
            sheet_row(ID='t2', Date='2026/01/10', Weight=65, RPE=''),
        ]), MASTER)
        compared = set_comparison(log, 27, '2026-01-10')
        self.assertEqual(compared['Previous'].tolist(), ['60.0 kg × 8 @8', '—'])
        self.assertEqual(compared['Today'].tolist(), ['62.5 kg × 8 @8.5', '65.0 kg × 8'])


class TextColumnTests(unittest.TestCase):
    def test_numeric_memo_from_sheet_is_text_and_not_a_false_conflict(self):
        raw = pd.DataFrame([sheet_row(Memo=5, Unit='kg', **{'Set Type': 'Main'})])
        log = prepare_log(raw, MASTER)
        self.assertEqual(log['Memo'].tolist(), ['5'])
        prepared = log.to_dict('records')
        edits, deleted = collect_history_changes(prepared, [dict(prepared[0], Weight=62.5)])
        self.assertEqual(edits, {'r1': {'Weight': 62.5}})
        requests = history_update_requests(1, HEADERS, raw.to_dict('records'), edits, deleted, prepared)
        self.assertEqual(len(requests), 1)
        # Deleting checks every editable field, including the numeric memo.
        self.assertEqual(len(history_update_requests(1, HEADERS, raw.to_dict('records'), {}, ['r1'], prepared)), 1)


class UnitAndWarmupTests(unittest.TestCase):
    def test_lb_spellings_are_converted_to_kg(self):
        log = prepare_log(pd.DataFrame([
            sheet_row(ID='a', Weight=100, Unit='lb'), sheet_row(ID='b', Weight=100, Unit='LBS '),
            sheet_row(ID='c', Weight=100, Unit='kg'),
        ]), MASTER)
        self.assertEqual(log['Weight (kg)'].round(2).tolist(), [45.36, 45.36, 100.0])
        self.assertEqual(log['Volume (kg)'].iloc[2], 800.0)

    def test_warmup_spellings_are_excluded(self):
        log = prepare_log(pd.DataFrame([
            sheet_row(ID='a', **{'Set Type': 'Up'}), sheet_row(ID='b', **{'Set Type': 'Warm-up'}),
            sheet_row(ID='c', **{'Set Type': ''}), sheet_row(ID='d', **{'Set Type': 'Main'}),
        ]), MASTER)
        self.assertEqual(analysis_records(log, 27, include_warmups=False)['ID'].tolist(), ['c', 'd'])


class ExerciseKindTests(unittest.TestCase):
    def test_declared_type_wins_over_name(self):
        self.assertEqual(exercise_kind({'exercise_name': 'Dip', 'exercise_type': 'Assisted'}), 'assisted')
        self.assertEqual(exercise_kind({'exercise_name': 'Assisted Dip', 'exercise_type': ''}), 'assisted')
        self.assertEqual(exercise_kind({'exercise_name': 'Push-up', 'equipment_type': 'Bodyweight'}), 'bodyweight')
        self.assertEqual(exercise_kind({'exercise_name': 'Bench', 'exercise_type': float('nan')}), 'loaded')


class HistoryValidationTests(unittest.TestCase):
    def test_reports_invalid_values_and_ignores_deleted_rows(self):
        rows = [
            {'Weight': 60, 'Reps': 8, 'RPE': float('nan')},
            {'Weight': None, 'Reps': -1, 'RPE': 11},
            {'Weight': 60, 'Reps': 7.5, 'RPE': ''},
            {'Weight': None, 'Reps': -1, 'RPE': 11, 'Delete': True},
        ]
        problems = validate_history_rows(rows)
        self.assertEqual(problems, [
            'Row 2: Weight must be a number.',
            'Row 2: Reps must be a whole number of 0 or more.',
            'Row 2: RPE must be between 1 and 10, or blank.',
            'Row 3: Reps must be a whole number of 0 or more.',
        ])

    def test_negative_assistance_weight_is_allowed(self):
        self.assertEqual(validate_history_rows([{'Weight': -20, 'Reps': 8, 'RPE': None}]), [])


class LogHelperTests(unittest.TestCase):
    def test_template_progress_counts_sets_on_the_day(self):
        log = prepare_log(pd.DataFrame([
            sheet_row(ID='a'), sheet_row(ID='b'),
            sheet_row(ID='c', ExerciseID=28), sheet_row(ID='d', Date='2026/01/09', ExerciseID=28),
        ]), MASTER)
        self.assertEqual(
            template_progress(log, ['28', '27', '99'], datetime.date(2026, 1, 10)),
            {'28': 1, '27': 2, '99': 0},
        )
        self.assertEqual(template_progress(pd.DataFrame(), ['27'], datetime.date(2026, 1, 10)), {'27': 0})

    def test_pending_rows_are_added_once(self):
        log = pd.DataFrame([sheet_row(ID='a')])
        log.attrs['sheet_headers'] = HEADERS
        merged = merge_pending_rows(log, [sheet_row(ID='a'), sheet_row(ID='new', Weight=70)])
        self.assertEqual(merged['ID'].tolist(), ['a', 'new'])
        self.assertEqual(merged.attrs['sheet_headers'], HEADERS)
        self.assertIs(merge_pending_rows(log, []), log)


if __name__ == '__main__':
    unittest.main()
