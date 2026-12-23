"""Previous-set recall, est. 1RM, personal records and the day summary."""
import datetime
import unittest

import pandas as pd

from workout_data import (
    day_summary, e1rm_summary, exercise_records, personal_records, prepare_log,
    previous_matching_set, valid_log_rows,
)

MASTER = pd.DataFrame([
    {'exercise_id': 1, 'exercise_name': 'Bench'},
    {'exercise_id': 2, 'exercise_name': 'Row'},
    {'exercise_id': 3, 'exercise_name': 'Assisted Dip'},
])


def log_of(*rows):
    defaults = {'Target': '', 'Exercise': '', 'Unit': 'kg', 'RPE': '', 'Set Type': 'Main', 'Memo': ''}
    raw = pd.DataFrame([{**defaults, 'ID': str(index), **row} for index, row in enumerate(rows)])
    return prepare_log(raw, MASTER)


def bench(log):
    return exercise_records(valid_log_rows(log), 1)


class PreviousSetTests(unittest.TestCase):
    def setUp(self):
        self.log = log_of(
            {'Date': '2026/01/08', 'ExerciseID': 1, 'Weight': 40, 'Reps': 10, 'Set Type': 'Up'},
            {'Date': '2026/01/08', 'ExerciseID': 1, 'Weight': 60, 'Reps': 8},
            {'Date': '2026/01/08', 'ExerciseID': 1, 'Weight': 62.5, 'Reps': 6},
            {'Date': '2026/01/10', 'ExerciseID': 1, 'Weight': 40, 'Reps': 10, 'Set Type': 'Up'},
            {'Date': '2026/01/10', 'ExerciseID': 1, 'Weight': 60, 'Reps': 8},
        )

    def test_next_working_set_matches_the_same_position_last_time(self):
        record = previous_matching_set(bench(self.log), datetime.date(2026, 1, 10), 'Main')
        self.assertEqual((record['Weight'], record['Reps'], record['Set No.']), (62.5, 6, 2))

    def test_warmups_are_counted_separately(self):
        self.assertIsNone(previous_matching_set(bench(self.log), datetime.date(2026, 1, 10), 'Up'))
        record = previous_matching_set(bench(self.log), datetime.date(2026, 1, 9), 'Up')
        self.assertEqual((record['Weight'], record['Set No.']), (40, 1))

    def test_nothing_when_last_time_had_fewer_sets_or_no_history(self):
        log = log_of(*([{'Date': '2026/01/10', 'ExerciseID': 1, 'Weight': 60, 'Reps': 8}] * 1))
        self.assertIsNone(previous_matching_set(bench(log), datetime.date(2026, 1, 10), 'Main'))
        self.assertIsNone(previous_matching_set(bench(self.log).iloc[0:0], datetime.date(2026, 1, 10), 'Main'))


class OneRepMaxTests(unittest.TestCase):
    def test_day_previous_and_best_before_ignore_warmups(self):
        log = log_of(
            {'Date': '2026/01/01', 'ExerciseID': 1, 'Weight': 70, 'Reps': 3},
            {'Date': '2026/01/08', 'ExerciseID': 1, 'Weight': 60, 'Reps': 8},
            {'Date': '2026/01/10', 'ExerciseID': 1, 'Weight': 100, 'Reps': 1, 'Set Type': 'Up'},
            {'Date': '2026/01/10', 'ExerciseID': 1, 'Weight': 62.5, 'Reps': 8},
        )
        result = e1rm_summary(bench(log), datetime.date(2026, 1, 10))
        self.assertAlmostEqual(result['day'], 62.5 * (1 + 8 / 30))
        self.assertAlmostEqual(result['previous'], 60 * (1 + 8 / 30))
        self.assertAlmostEqual(result['best_before'], 70 * (1 + 3 / 30))

    def test_empty_history_has_no_values(self):
        self.assertEqual(e1rm_summary(pd.DataFrame(), datetime.date(2026, 1, 10)),
                         {'day': None, 'previous': None, 'best_before': None})


class PersonalRecordTests(unittest.TestCase):
    def setUp(self):
        self.prior = bench(log_of(
            {'Date': '2026/01/01', 'ExerciseID': 1, 'Weight': 60, 'Reps': 8},
            {'Date': '2026/01/01', 'ExerciseID': 1, 'Weight': 62.5, 'Reps': 5},
            {'Date': '2026/01/05', 'ExerciseID': 1, 'Weight': 60, 'Reps': 12, 'Set Type': 'Up'},
        ))

    def test_more_reps_at_same_weight_and_new_estimate(self):
        messages = personal_records(self.prior, 60.0, 'kg', 10, 'loaded', 'Main')
        self.assertEqual(messages[0], 'First time 10 reps at 60 kg (previous best 8)')
        self.assertTrue(messages[1].startswith('New est. 1RM: 80.0 kg'))

    def test_heaviest_and_unit_conversion(self):
        self.assertIn('Heaviest yet: 65 kg', personal_records(self.prior, 65.0, 'kg', 1, 'loaded'))
        # 132.3 lbs is 60 kg: compared with the 60 kg sets.
        self.assertEqual(personal_records(self.prior, 132.277, 'lbs', 9, 'loaded')[0][:25], 'First time 9 reps at 132.')

    def test_no_record_for_warmups_equal_reps_or_first_ever_set(self):
        self.assertEqual(personal_records(self.prior, 60.0, 'kg', 10, 'loaded', 'Up'), [])
        self.assertEqual(personal_records(self.prior, 60.0, 'kg', 8, 'loaded'), [])
        self.assertEqual(personal_records(self.prior.iloc[0:0], 60.0, 'kg', 8, 'loaded'), [])

    def test_assisted_compares_same_assistance_and_least_assistance(self):
        prior = exercise_records(valid_log_rows(log_of(
            {'Date': '2026/01/01', 'ExerciseID': 3, 'Weight': -30, 'Reps': 8},
        )), 3)
        self.assertEqual(personal_records(prior, -30.0, 'kg', 9, 'assisted'),
                         ['First time 9 reps at -30 kg (previous best 8)'])
        self.assertEqual(personal_records(prior, -25.0, 'kg', 5, 'assisted'), ['Least assistance yet: -25 kg'])


class DaySummaryTests(unittest.TestCase):
    def test_working_sets_per_exercise_and_active_days(self):
        log = log_of(
            {'Date': '2026/01/04', 'ExerciseID': 2, 'Weight': 40, 'Reps': 10},
            {'Date': '2026/01/08', 'ExerciseID': 1, 'Weight': 60, 'Reps': 8},
            {'Date': '2026/01/10', 'ExerciseID': 1, 'Weight': 40, 'Reps': 10, 'Set Type': 'Up'},
            {'Date': '2026/01/10', 'ExerciseID': 1, 'Weight': 60, 'Reps': 8},
            {'Date': '2026/01/10', 'ExerciseID': 2, 'Weight': 40, 'Reps': 10},
            {'Date': '2026/01/10', 'ExerciseID': 1, 'Weight': 60, 'Reps': 7},
        )
        summary = day_summary(log, datetime.date(2026, 1, 10), {'1': 'Bench', '2': 'Row'})
        self.assertEqual(summary, {'exercises': [('Bench', 2), ('Row', 1)], 'sets': 3, 'active_days': 3})

    def test_empty_day(self):
        log = log_of({'Date': '2026/01/04', 'ExerciseID': 2, 'Weight': 40, 'Reps': 10})
        self.assertEqual(day_summary(log, datetime.date(2026, 1, 20), {}),
                         {'exercises': [], 'sets': 0, 'active_days': 0})


if __name__ == '__main__':
    unittest.main()


class ReviewRoundThreeTests(unittest.TestCase):
    def test_assisted_records_compare_absolute_assistance(self):
        def prior(weight, reps):
            return exercise_records(valid_log_rows(log_of(
                {'Date': '2026/01/01', 'ExerciseID': 3, 'Weight': weight, 'Reps': reps})), 3)
        # Assistance stored as positive numbers works like negative ones.
        self.assertEqual(personal_records(prior(20, 8), 15.0, 'kg', 5, 'assisted'), ['Least assistance yet: 15 kg'])
        self.assertEqual(personal_records(prior(-20, 8), -15.0, 'kg', 5, 'assisted'), ['Least assistance yet: -15 kg'])
        self.assertEqual(personal_records(prior(-20, 4), 20.0, 'kg', 6, 'assisted'),
                         ['First time 6 reps at 20 kg (previous best 4)'])

    def test_failed_zero_rep_sets_do_not_raise_bests(self):
        log = log_of(
            {'Date': '2026/01/01', 'ExerciseID': 1, 'Weight': 60, 'Reps': 8},
            {'Date': '2026/01/01', 'ExerciseID': 1, 'Weight': 120, 'Reps': 0},
        )
        self.assertAlmostEqual(e1rm_summary(bench(log), datetime.date(2026, 1, 2))['best_before'], 76.0)
        self.assertIn('Heaviest yet: 70 kg', personal_records(bench(log), 70.0, 'kg', 1, 'loaded'))

    def test_missing_optional_columns_are_blank_and_reported(self):
        raw = pd.DataFrame([{'ID': 'a', 'Date': '2026/01/01', 'ExerciseID': 1, 'Weight': 60, 'Reps': 8}])
        raw.attrs['sheet_headers'] = list(raw.columns)
        log = prepare_log(raw, MASTER)
        self.assertEqual(log.attrs['missing_columns'], ['Unit', 'RPE', 'Set Type', 'Memo'])
        self.assertEqual((log['Unit'].iloc[0], log['Memo'].iloc[0], log['Set Type'].iloc[0]), ('kg', '', ''))
        self.assertTrue(log['RPE'].isna().all())

    def test_text_read_from_the_sheet_keeps_leading_zeros(self):
        raw = pd.DataFrame([{'ID': '17', 'Date': '2026/01/01', 'ExerciseID': '1', 'Weight': '60',
                             'Reps': '8', 'Unit': 'kg', 'RPE': '8.5', 'Set Type': 'Main', 'Memo': '001'}])
        log = prepare_log(raw, MASTER)
        self.assertEqual(log['Memo'].iloc[0], '001')
        self.assertEqual((log['Weight'].iloc[0], log['Reps'].iloc[0], log['RPE'].iloc[0]), (60, 8, 8.5))
        self.assertEqual(log['Data Issues'].iloc[0], [])


class ReviewRoundFourTests(unittest.TestCase):
    def test_estimate_skips_failed_and_unloaded_sets(self):
        from workout_data import estimated_1rm
        self.assertAlmostEqual(estimated_1rm(90.0, 5), 105.0)
        self.assertTrue(pd.isna(estimated_1rm(120.0, 0)))
        self.assertTrue(pd.isna(estimated_1rm(0.0, 10)))
        self.assertTrue(pd.isna(estimated_1rm(-20.0, 8)))

    def test_log_and_analysis_agree_when_a_heavy_set_failed(self):
        from workout_data import daily_progress
        log = log_of(
            {'Date': '2026/01/01', 'ExerciseID': 1, 'Weight': 120, 'Reps': 0},
            {'Date': '2026/01/01', 'ExerciseID': 1, 'Weight': 90, 'Reps': 5},
            {'Date': '2026/01/03', 'ExerciseID': 1, 'Weight': 130, 'Reps': 0},
        )
        self.assertAlmostEqual(e1rm_summary(bench(log), datetime.date(2026, 1, 1))['day'], 105.0)
        progress = daily_progress(bench(log))
        # The day with only a failed set has no point instead of 0 or 130.
        self.assertEqual(progress['Estimated 1RM (kg)'].round(1).tolist(), [105.0])
        self.assertAlmostEqual(bench(log)['Estimated 1RM (kg)'].max(), 105.0)

    def test_all_failed_sets_give_no_estimate(self):
        log = log_of({'Date': '2026/01/01', 'ExerciseID': 1, 'Weight': 120, 'Reps': 0})
        self.assertTrue(bench(log)['Estimated 1RM (kg)'].dropna().empty)
        self.assertEqual(e1rm_summary(bench(log), datetime.date(2026, 1, 1))['day'], None)

    def missing_unit_log(self):
        from workout_data import history_update_requests
        headers = ['ID', 'Date', 'ExerciseID', 'Target', 'Weight', 'Reps', 'RPE', 'Set Type', 'Memo']
        sheet_rows = [{'ID': 'a', 'Date': '2026/01/01', 'ExerciseID': '1', 'Target': '', 'Weight': '60',
                       'Reps': '8', 'RPE': '', 'Set Type': 'Main', 'Memo': ''}]
        raw = pd.DataFrame(sheet_rows)
        raw.attrs['sheet_headers'] = headers
        shown = prepare_log(raw, MASTER).to_dict('records')
        return lambda edits, deleted: history_update_requests(0, headers, sheet_rows, edits, deleted, shown)

    def test_deleting_without_unit_column_is_not_a_conflict(self):
        requests = self.missing_unit_log()({}, ['a'])
        self.assertEqual(len(requests), 1)
        self.assertIn('deleteDimension', requests[0])

    def test_editing_a_column_the_sheet_lacks_stops_with_a_clear_message(self):
        with self.assertRaisesRegex(ValueError, 'Training Log has no Unit column'):
            self.missing_unit_log()({'a': {'Unit': 'lbs'}}, [])
