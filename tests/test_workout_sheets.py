"""Persistence checks use an in-memory sheet; Google is never contacted."""

import unittest
import uuid
from unittest.mock import MagicMock

import workout_sheets as sheets


class FakeSheet:
    def __init__(self, title, headers, rows=(), sheet_id=1):
        self.title = title
        self.id = sheet_id
        self.headers = list(headers)
        self.rows = [dict(row) for row in rows]
        self.updates = []
        self.appended = []

    def row_values(self, number):
        assert number == 1
        return list(self.headers)

    def get_all_records(self, numericise_ignore=()):
        # The app reads with numericise_ignore=['all']: every cell comes back as text.
        as_text = list(numericise_ignore) == ['all']
        return [{header: (str(row.get(header, '')) if as_text else row.get(header, ''))
                 for header in self.headers} for row in self.rows]

    def update_cell(self, row, column, value):
        assert row == 1
        self.headers.insert(column - 1, value)

    def append_row(self, values, value_input_option):
        self.appended.append((values, value_input_option))
        if not self.headers:
            self.headers = list(values)
        else:
            self.rows.append(dict(zip(self.headers, values)))

    def batch_update(self, updates, value_input_option):
        self.updates.append((updates, value_input_option))


class FakeSpreadsheet:
    def __init__(self, *worksheets):
        self.sheets = {sheet.title: sheet for sheet in worksheets}
        self.requests = []

    def worksheets(self):
        return list(self.sheets.values())

    def worksheet(self, title):
        return self.sheets[title]

    def add_worksheet(self, title, rows, cols):
        sheet = FakeSheet(title, [])
        self.sheets[title] = sheet
        return sheet

    def batch_update(self, body):
        self.requests.append(body)

    def values_batch_get(self, ranges):
        self.value_requests = getattr(self, 'value_requests', []) + [list(ranges)]
        result = []
        for name in ranges:
            sheet = self.sheets[name.strip("'").replace("''", "'")]
            values = [list(sheet.headers)] if sheet.headers else []
            values += [[str(row.get(header, '')) for header in sheet.headers] for row in sheet.rows]
            # The API omits trailing blank cells.
            while values and values[-1] == []:
                values.pop()
            values = [row[:max([i + 1 for i, cell in enumerate(row) if cell != ''], default=0)] for row in values]
            result.append({'range': name, 'values': values} if values else {'range': name})
        return {'valueRanges': result}


class PersistenceTests(unittest.TestCase):
    def test_worksheet_metadata_lookup_is_cached_and_can_be_cleared(self):
        spreadsheet = MagicMock()
        worksheet = MagicMock()
        worksheet.title = sheets.TRAINING_LOG
        spreadsheet.worksheets.return_value = [worksheet]

        sheets.clear_sheet_cache()
        self.assertIs(sheets.get_worksheet(spreadsheet, sheets.TRAINING_LOG), worksheet)
        self.assertIs(sheets.get_worksheet(spreadsheet, sheets.TRAINING_LOG), worksheet)
        self.assertEqual(spreadsheet.worksheets.call_count, 1)

        sheets.clear_sheet_cache()
        self.assertIs(sheets.get_worksheet(spreadsheet, sheets.TRAINING_LOG), worksheet)
        self.assertEqual(spreadsheet.worksheets.call_count, 2)
        with self.assertRaisesRegex(ValueError, "Sheet 'Nope' not found"):
            sheets.get_worksheet(spreadsheet, 'Nope')

    def test_read_log_fetches_only_log_and_keeps_headers_when_empty(self):
        spreadsheet = MagicMock()
        log = MagicMock()
        headers = ['ID', 'Date', 'ExerciseID', 'Weight']
        log.row_values.return_value = headers
        log.get_all_records.return_value = []
        log.title = sheets.TRAINING_LOG
        spreadsheet.worksheets.return_value = [log]
        sheets.clear_sheet_cache()

        frame = sheets.read_log(spreadsheet)
        self.assertEqual(list(frame.columns), headers)
        self.assertEqual(frame.attrs['sheet_headers'], headers)
        spreadsheet.worksheets.assert_called_once_with()

    def test_append_with_cached_headers_skips_header_and_master_reads(self):
        spreadsheet = MagicMock()
        log = MagicMock()
        log.title = sheets.TRAINING_LOG
        spreadsheet.worksheets.return_value = [log]
        sheets.clear_sheet_cache()
        log_headers = ['Date', 'ID', 'ExerciseID', 'Exercise', 'Weight']
        master_headers = ['exercise_name', 'exercise_id']

        for date, weight in [('2026/01/01', 40), ('2026/01/02', 45)]:
            sheets.append_log(
                spreadsheet,
                {'Date': date, 'ExerciseID': '27', 'Weight': weight},
                log_headers=log_headers,
                master_headers=master_headers,
            )

        self.assertEqual(log.row_values.call_count, 0)
        self.assertEqual(spreadsheet.worksheets.call_count, 1)
        self.assertEqual(log.append_row.call_count, 2)
        first_values = log.append_row.call_args_list[0].args[0]
        self.assertEqual(first_values[0], '2026/01/01')
        self.assertEqual(uuid.UUID(first_values[1]).version, 4)
        self.assertEqual(first_values[2:3], ['27'])
        self.assertTrue(first_values[3].startswith('=IF('))
        self.assertIn("'Exercise Master'!$B:$B", first_values[3])
        self.assertEqual(first_values[4], 40)
        self.assertEqual(log.append_row.call_args_list[0].kwargs['value_input_option'], 'USER_ENTERED')

    def test_read_reference_data_fetches_only_reference_sheets(self):
        sheets.clear_sheet_cache()
        spreadsheet = MagicMock()
        sheets_by_title = []
        for title in (sheets.TRAINING_LOG, sheets.EXERCISE_MASTER, sheets.CONSTANTS, sheets.TEMPLATE_MASTER):
            worksheet = MagicMock()
            worksheet.title = title
            sheets_by_title.append(worksheet)
        spreadsheet.worksheets.return_value = sheets_by_title
        spreadsheet.values_batch_get.return_value = {'valueRanges': [
            {'values': [['exercise_id', 'exercise_name'], ['27', 'Row']]},
            {'values': [['Category', 'Value'], ['Unit', 'kg']]},
            {'values': [['template_id', 'template_name', 'exercise_ids']]},
        ]}

        master, constants, templates = sheets.read_reference_data(spreadsheet)
        spreadsheet.worksheets.assert_called_once_with()
        spreadsheet.values_batch_get.assert_called_once_with(
            ["'Exercise Master'", "'Constants'", "'Template Master'"])
        self.assertEqual(spreadsheet.worksheet.call_count, 0)
        for worksheet in sheets_by_title:
            worksheet.get_all_records.assert_not_called()
            worksheet.row_values.assert_not_called()
        self.assertEqual(master.to_dict('records'), [{'exercise_id': '27', 'exercise_name': 'Row'}])
        self.assertEqual(list(templates.columns), ['template_id', 'template_name', 'exercise_ids'])
        # The Training Log read reuses the same sheet list.
        sheets.get_worksheet(spreadsheet, sheets.TRAINING_LOG)
        spreadsheet.worksheets.assert_called_once_with()

    def test_batch_values_are_padded_and_kept_as_text_like_read_records(self):
        frame = sheets.table_from_values([
            ['ID', 'Weight', 'Memo', 'Extra'], ['1', '62.5', '', 'x'], ['2', '60'], ['007', 'heavy', '1.0'],
        ])
        self.assertEqual(frame.attrs['sheet_headers'], ['ID', 'Weight', 'Memo', 'Extra'])
        self.assertEqual(frame.to_dict('records'), [
            {'ID': '1', 'Weight': '62.5', 'Memo': '', 'Extra': 'x'},
            {'ID': '2', 'Weight': '60', 'Memo': '', 'Extra': ''},
            {'ID': '007', 'Weight': 'heavy', 'Memo': '1.0', 'Extra': ''},
        ])
        self.assertTrue(sheets.table_from_values([]).empty)
        self.assertEqual(sheets.table_from_values([['a', 'b']]).attrs['sheet_headers'], ['a', 'b'])
        with self.assertRaisesRegex(ValueError, 'duplicates'):
            sheets.table_from_values([['a', 'a'], ['1', '2']])

    def test_sheet_names_with_quotes_are_escaped(self):
        self.assertEqual(sheets.quoted_sheet_range("Bob's Log"), "'Bob''s Log'")

    def test_new_log_stores_lookup_formula_in_actual_exercise_column(self):
        log = FakeSheet(sheets.TRAINING_LOG, ['ID', 'ExerciseID', 'Exercise', 'Weight'])
        master = FakeSheet(sheets.EXERCISE_MASTER, ['exercise_id', 'exercise_name'])
        spreadsheet = FakeSpreadsheet(log, master)
        record = {'ID': 1, 'ExerciseID': '27', 'Weight': 40}
        sheets.append_log(spreadsheet, record)
        values, mode = log.appended[0]
        self.assertEqual(uuid.UUID(values[0]).version, 4)
        self.assertEqual(values[1], '27')
        self.assertTrue(values[2].startswith('=IF('))
        self.assertIn('INDEX($B:$B,ROW())', values[2])
        self.assertEqual(values[3], 40)
        self.assertEqual(mode, 'USER_ENTERED')
        self.assertNotIn('Exercise', record)

    def test_new_log_replaces_supplied_id_with_uuid(self):
        log = FakeSheet(sheets.TRAINING_LOG, ['ID', 'ExerciseID'])
        master = FakeSheet(sheets.EXERCISE_MASTER, ['exercise_id', 'exercise_name'])
        sheets.append_log(FakeSpreadsheet(log, master), {'ID': 17, 'ExerciseID': '27'})
        values, _ = log.appended[0]
        self.assertEqual(uuid.UUID(values[0]).version, 4)
        self.assertNotEqual(values[0], '17')

    def test_history_saves_existing_numeric_id_and_detects_concurrent_change(self):
        headers = ['ID', 'Date', 'ExerciseID', 'Target', 'Exercise', 'Weight', 'Unit',
                   'Reps', 'RPE', 'Set Type', 'Memo']
        baseline = {'ID': 17, 'Date': '2026/01/01', 'ExerciseID': 27, 'Target': '',
                    'Exercise': 'Row', 'Weight': 30, 'Unit': 'kg', 'Reps': 10,
                    'RPE': '', 'Set Type': '', 'Memo': ''}
        log = FakeSheet(sheets.TRAINING_LOG, headers, [baseline], sheet_id=7)
        spreadsheet = FakeSpreadsheet(log)
        sheets.save_history(spreadsheet, {'17': {'Weight': 35}}, [], [baseline])
        self.assertEqual(len(spreadsheet.requests), 1)
        self.assertEqual(spreadsheet.requests[0]['requests'][0]['updateCells']['rows'][0]['values'][0]
                         ['userEnteredValue'], {'numberValue': 35.0})

        log.rows[0]['Weight'] = 32
        with self.assertRaisesRegex(ValueError, 'Reload'):
            sheets.save_history(spreadsheet, {'17': {'Weight': 35}}, [], [baseline])
        self.assertEqual(len(spreadsheet.requests), 1)

    def test_description_changes_only_the_matching_cell(self):
        master = FakeSheet(sheets.EXERCISE_MASTER, ['exercise_id', 'exercise_name', 'description'], [
            {'exercise_id': 52, 'exercise_name': 'Hammer Curl', 'description': ''},
            {'exercise_id': 27, 'exercise_name': 'Row', 'description': ''},
        ])
        sheets.save_description(FakeSpreadsheet(master), '27.0', '=literal note')
        self.assertEqual(master.updates, [([{'range': 'C3', 'values': [['=literal note']]}], 'RAW')])

    def test_template_create_and_edit_preserve_other_columns(self):
        template = FakeSheet(sheets.TEMPLATE_MASTER, sheets.TEMPLATE_HEADERS + ['extra'], [
            {'template_id': 'TMP009'}, {'template_id': 'TMP002'},
        ])
        spreadsheet = FakeSpreadsheet(template)
        record = {'template_name': 'Pull', 'exercise_ids': '27|52', 'created_at': '2026/10/17', 'memo': ''}
        sheets.save_template(spreadsheet, record)
        values, mode = template.appended[0]
        self.assertEqual(values, ['TMP010', "'Pull", '27|52', '2026/10/17', '', ''])
        self.assertEqual(mode, 'USER_ENTERED')
        sheets.save_template(spreadsheet, {'template_name': 'New name'}, 'TMP002')
        self.assertEqual(template.updates, [([{'range': 'B3', 'values': [['New name']]}], 'RAW')])

    def test_deleting_templates_uses_current_rows_and_one_batch(self):
        template = FakeSheet(sheets.TEMPLATE_MASTER, sheets.TEMPLATE_HEADERS, [
            {'template_id': 'TMP003'}, {'template_id': 'TMP001'}, {'template_id': 'TMP002'},
        ], sheet_id=42)
        spreadsheet = FakeSpreadsheet(template)
        sheets.delete_templates(spreadsheet, ['TMP003', 'TMP002'])
        requests = spreadsheet.requests[0]['requests']
        self.assertEqual([r['deleteDimension']['range']['startIndex'] for r in requests], [3, 1])
        self.assertTrue(all(r['deleteDimension']['range']['sheetId'] == 42 for r in requests))

    def test_loading_never_creates_sheets_or_columns(self):
        spreadsheet = FakeSpreadsheet(
            FakeSheet(sheets.TRAINING_LOG, ['ID']),
            FakeSheet(sheets.EXERCISE_MASTER, ['exercise_id']),
            FakeSheet(sheets.CONSTANTS, ['Category']),
        )
        log, master, constants, templates = sheets.read_data(spreadsheet)
        self.assertNotIn(sheets.TEMPLATE_MASTER, spreadsheet.sheets)
        self.assertTrue(templates.attrs['missing_sheet'])
        self.assertTrue(templates.empty)
        memo_less = FakeSheet(sheets.TEMPLATE_MASTER, ['template_id', 'template_name', 'exercise_ids'])
        spreadsheet.sheets[sheets.TEMPLATE_MASTER] = memo_less
        sheets.clear_sheet_cache()  # Reload after the sheet was added.
        templates = sheets.read_reference_data(spreadsheet)[2]
        self.assertEqual(memo_less.headers, ['template_id', 'template_name', 'exercise_ids'])
        self.assertEqual(list(templates.columns), ['template_id', 'template_name', 'exercise_ids'])
        self.assertFalse(templates.attrs.get('missing_sheet', False))

    def test_template_update_into_a_missing_column_fails_without_writing(self):
        template = FakeSheet(sheets.TEMPLATE_MASTER, ['template_id', 'template_name', 'exercise_ids'],
                             [{'template_id': 'TMP001', 'template_name': 'Push', 'exercise_ids': '1'}])
        with self.assertRaisesRegex(ValueError, 'memo not found'):
            sheets.save_template(FakeSpreadsheet(template), {'template_name': 'Push 2', 'memo': 'x'}, 'TMP001')
        self.assertEqual(template.updates, [])

    def test_text_is_compared_exactly_and_a_vanished_column_is_a_change(self):
        shown = {'template_name': 'Push', 'exercise_ids': '27|28', 'memo': 'Week 1.0'}
        self.assertFalse(sheets.same_record(shown, dict(shown, memo='Week 1'), sheets.TEMPLATE_COMPARED_FIELDS))
        self.assertFalse(sheets.same_record(shown, dict(shown, memo='Week 1.0 '), sheets.TEMPLATE_COMPARED_FIELDS))
        self.assertTrue(sheets.same_record(shown, dict(shown, exercise_ids='27, 28'), sheets.TEMPLATE_COMPARED_FIELDS))
        without_memo = {key: value for key, value in shown.items() if key != 'memo'}
        self.assertFalse(sheets.same_record(shown, without_memo, sheets.TEMPLATE_COMPARED_FIELDS))
        self.assertTrue(sheets.same_record(without_memo, without_memo, sheets.TEMPLATE_COMPARED_FIELDS))

    def test_template_changed_or_replaced_elsewhere_is_not_overwritten_or_deleted(self):
        shown = {'template_id': 'TMP003', 'template_name': 'Push', 'exercise_ids': '1|2',
                 'created_at': '2026/12/01', 'memo': ''}
        # Meanwhile TMP003 was deleted and a different template reused the ID.
        replaced = dict(shown, template_name='Legs', exercise_ids='7', created_at='2026/12/23')
        template = FakeSheet(sheets.TEMPLATE_MASTER, sheets.TEMPLATE_HEADERS, [replaced], sheet_id=5)
        spreadsheet = FakeSpreadsheet(template)
        with self.assertRaisesRegex(ValueError, 'changed in another view'):
            sheets.save_template(spreadsheet, {'template_name': 'Push v2'}, 'TMP003', expected=shown)
        with self.assertRaisesRegex(ValueError, 'changed in another view'):
            sheets.delete_templates(spreadsheet, ['TMP003'], {'TMP003': shown})
        self.assertEqual(template.updates, [])
        self.assertEqual(spreadsheet.requests, [])

    def test_unchanged_template_updates_and_deletes_with_numeric_values_from_sheet(self):
        shown = {'template_id': 'TMP001', 'template_name': 'Push', 'exercise_ids': '27',
                 'created_at': '2026/12/01', 'memo': ''}
        # gspread returns a lone numeric ID as a number.
        template = FakeSheet(sheets.TEMPLATE_MASTER, sheets.TEMPLATE_HEADERS,
                             [dict(shown, exercise_ids=27)], sheet_id=5)
        spreadsheet = FakeSpreadsheet(template)
        sheets.save_template(spreadsheet, {'memo': 'new'}, 'TMP001', expected=shown)
        self.assertEqual(template.updates, [([{'range': 'E2', 'values': [['new']]}], 'RAW')])
        sheets.delete_templates(spreadsheet, ['TMP001'], {'TMP001': shown})
        self.assertEqual(len(spreadsheet.requests), 1)

    def test_missing_record_reports_error_instead_of_overwriting_another_row(self):
        template = FakeSheet(sheets.TEMPLATE_MASTER, sheets.TEMPLATE_HEADERS, [{'template_id': 'TMP001'}])
        with self.assertRaisesRegex(ValueError, 'no longer exists'):
            sheets.save_template(FakeSpreadsheet(template), {'template_name': 'New'}, 'TMP002')
        self.assertEqual(template.updates, [])



class FormulaSafetyTests(unittest.TestCase):
    LOG_HEADERS = ['Date', 'ID', 'ExerciseID', 'Exercise', 'Weight', 'Unit', 'Reps', 'RPE', 'Memo']
    MASTER_HEADERS = ['exercise_id', 'exercise_name']

    def setUp(self):
        sheets.clear_sheet_cache()

    def test_new_log_keeps_formula_like_memo_as_text_and_returns_saved_row(self):
        log = FakeSheet('Training Log', self.LOG_HEADERS)
        master = FakeSheet('Exercise Master', self.MASTER_HEADERS)
        record = {'Date': '2026/01/10', 'ExerciseID': '27', 'Weight': -20.0, 'Unit': 'kg',
                  'Reps': 8, 'RPE': 8.5, 'Memo': '=1+1'}
        saved = sheets.append_log(FakeSpreadsheet(log, master), record)
        values, mode = log.appended[0]
        self.assertEqual(mode, 'USER_ENTERED')
        row = dict(zip(self.LOG_HEADERS, values))
        self.assertEqual(row['Memo'], "'=1+1")
        self.assertEqual(row['Date'], '2026/01/10')
        self.assertEqual(row['Weight'], -20.0)
        self.assertTrue(row['Exercise'].startswith('=IF('))
        self.assertEqual(saved['Memo'], '=1+1')
        self.assertEqual(saved['ID'], row['ID'])
        self.assertEqual(saved['RPE'], 8.5)

    def test_new_template_keeps_formula_like_name_and_memo_as_text(self):
        template = FakeSheet('Template Master', sheets.TEMPLATE_HEADERS)
        sheets.save_template(FakeSpreadsheet(template), {
            'template_name': '=1+1', 'exercise_ids': '27|28', 'memo': '+5kg next time',
            'created_at': '2026/01/10',
        })
        row = dict(zip(sheets.TEMPLATE_HEADERS, template.appended[0][0]))
        self.assertEqual(row['template_name'], "'=1+1")
        self.assertEqual(row['memo'], "'+5kg next time")
        self.assertEqual(row['created_at'], '2026/01/10')
        self.assertEqual(row['exercise_ids'], '27|28')

    def test_text_columns_are_stored_as_typed_and_other_values_are_parsed(self):
        for typed in ('001', '1/2', '10%', 'TRUE', 'slow tempo'):
            self.assertEqual(sheets.literal_text('Memo', typed), "'" + typed)
        self.assertEqual(sheets.literal_text('Memo', ''), '')
        self.assertEqual(sheets.literal_text('Weight', -2.5), -2.5)
        self.assertEqual(sheets.literal_text('ExerciseID', '27'), '27')
        self.assertEqual(sheets.literal_text('Date', '2026/12/23'), '2026/12/23')

    def test_added_set_with_number_like_memo_can_be_deleted_before_reload(self):
        from workout_data import history_update_requests, prepare_log
        import pandas as pd
        log = FakeSheet('Training Log', self.LOG_HEADERS)
        master = FakeSheet('Exercise Master', self.MASTER_HEADERS)
        record = {'Date': '2026/01/10', 'ExerciseID': '27', 'Weight': 60.0, 'Unit': 'kg',
                  'Reps': 8, 'RPE': '', 'Memo': '001'}
        saved = sheets.append_log(FakeSpreadsheet(log, master), record)
        # Sheets drops the apostrophe: the stored cell is the text "001".
        stored = {key: (value[1:] if isinstance(value, str) and value.startswith("'") else value)
                  for key, value in zip(self.LOG_HEADERS, log.appended[0][0])}
        shown = prepare_log(pd.DataFrame([saved]), pd.DataFrame([{'exercise_id': 27, 'exercise_name': 'Row'}]))
        requests = history_update_requests(1, self.LOG_HEADERS, [stored], {}, [saved['ID']], shown.to_dict('records'))
        self.assertEqual(len(requests), 1)


if __name__ == '__main__':
    unittest.main()
