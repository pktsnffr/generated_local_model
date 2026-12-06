"""Consolidated configuration migration, validation, formatting and atomic writes."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import unittest

from server_config import (check_config, defaults, format_config, load_config, section,
                           validate_config, validate_harness, write_json)


class ServerConfigurationTests(unittest.TestCase):
    def test_first_load_writes_private_defaults_and_returns_independent_values(self):
        with tempfile.TemporaryDirectory() as temp:
            value = load_config(temp)
            path = Path(temp) / 'server.json'
            self.assertEqual(value, defaults())
            self.assertTrue(path.read_text().endswith('\n'))
            if os.name != 'nt':
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            value['harness']['web_permission'] = 'allow'
            self.assertEqual(section(temp, 'harness')['web_permission'], 'ask')
            self.assertEqual(list(Path(temp).glob('*.tmp')), [])

    def test_legacy_sections_are_merged_once_without_changing_original_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            legacy = {'harness.json': {'web_permission': 'allow', 'satellite': {'timeout_seconds': 35}},
                      'upload_settings.json': {'docling_ocr': False, 'max_batch_files': 11},
                      'image_generation.json': {'model': '/models/local image', 'enabled': True}}
            before = {}
            for filename, value in legacy.items():
                path = root / filename
                path.write_text(json.dumps(value))
                before[filename] = path.read_bytes()
            value = load_config(root)
            self.assertEqual(value['harness']['web_permission'], 'allow')
            self.assertEqual(value['harness']['satellite']['timeout_seconds'], 35)
            self.assertEqual(value['harness']['satellite']['endpoint'], 'tcp://satellite:5557')
            self.assertFalse(value['uploads']['docling_ocr'])
            self.assertEqual(value['uploads']['max_batch_files'], 11)
            self.assertTrue(value['images']['enabled'])
            self.assertEqual(value['images']['model'], '/models/local image')
            for filename, raw in before.items():
                self.assertEqual((root / filename).read_bytes(), raw)
            # Once published, later legacy edits cannot unexpectedly change policy.
            (root / 'harness.json').write_text('{invalid')
            self.assertEqual(load_config(root), value)

    def test_invalid_legacy_settings_do_not_publish_partial_configuration(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / 'harness.json'
            path.write_text('{"web_permission":"anything"}')
            with self.assertRaisesRegex(ValueError, 'harness.web_permission'):
                load_config(root)
            self.assertFalse((root / 'server.json').exists())
            self.assertEqual(json.loads(path.read_text()), {'web_permission': 'anything'})

    def test_unknown_legacy_options_are_not_silently_migrated(self):
        with tempfile.TemporaryDirectory() as temp:
            Path(temp, 'upload_settings.json').write_text('{"max_batch_fiels":2}')
            with self.assertRaisesRegex(ValueError, 'uploads.*unknown options: max_batch_fiels'):
                load_config(temp)
            self.assertFalse(Path(temp, 'server.json').exists())

    def test_existing_configuration_wins_and_is_never_overwritten_on_load(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'server.json'
            value = defaults()
            value['harness']['web_permission'] = 'deny'
            raw = json.dumps(value, separators=(',', ':'))
            path.write_text(raw)
            Path(temp, 'harness.json').write_text('{"web_permission":"allow"}')
            self.assertEqual(load_config(temp)['harness']['web_permission'], 'deny')
            self.assertEqual(path.read_text(), raw)

    def test_duplicate_nonfinite_and_oversized_json_are_rejected(self):
        for raw, message in [('{"schema_version":1,"schema_version":2}', 'Duplicate JSON option'),
                             ('{"n":NaN}', 'Non-finite JSON'),
                             (' ' * 65537, 'exceeds 64 KiB')]:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / 'server.json'
                path.write_text(raw)
                with self.assertRaisesRegex(ValueError, message):
                    check_config(path)

    def test_validation_identifies_section_and_option(self):
        changes = [(['harness', 'max_tool_rounds'], True, 'harness.max_tool_rounds'),
                   (['harness', 'satellite', 'endpoint'], 'tcp://satellite:9999', 'satellite.endpoint'),
                   (['harness', 'satellite', 'ssh_target'], 'gnat@satellite;bad', 'satellite.ssh_target'),
                   (['uploads', 'max_file_bytes'], 1, 'uploads.max_file_bytes'),
                   (['images', 'width'], 513, 'images.width'),
                   (['images', 'guidance_scale'], float('nan'), 'images.guidance_scale')]
        for keys, invalid, message in changes:
            with self.subTest(option=message):
                value = defaults()
                parent = value
                for key in keys[:-1]:
                    parent = parent[key]
                parent[keys[-1]] = invalid
                with self.assertRaisesRegex(ValueError, message):
                    validate_config(value)

    def test_unknown_missing_sections_and_schema_are_rejected(self):
        value = defaults()
        value['extra'] = {}
        with self.assertRaisesRegex(ValueError, 'server.json.*unknown options: extra'):
            validate_config(value)
        value = defaults()
        del value['images']['model']
        with self.assertRaisesRegex(ValueError, 'images.*missing options: model'):
            validate_config(value)
        value = defaults()
        value['schema_version'] = True
        with self.assertRaisesRegex(ValueError, 'schema_version'):
            validate_config(value)

    def test_format_normalizes_order_spacing_and_keeps_values(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'server.json'
            value = defaults()
            value['harness']['web_permission'] = 'allow'
            def reverse(item):
                return {key: reverse(item[key]) for key in reversed(item)} if isinstance(item, dict) else item
            path.write_text(json.dumps(reverse(value), separators=(',', ':')))
            formatted = format_config(path)
            self.assertEqual(formatted, value)
            self.assertEqual(path.read_text(), json.dumps(value, indent=2) + '\n')
            self.assertEqual(list(Path(temp).glob('*.tmp')), [])

    def test_format_does_not_replace_invalid_configuration(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'server.json'
            path.write_text('{not valid')
            with self.assertRaises(ValueError):
                format_config(path)
            self.assertEqual(path.read_text(), '{not valid')

    def test_concurrent_migration_publishes_only_complete_json(self):
        with tempfile.TemporaryDirectory() as temp:
            Path(temp, 'harness.json').write_text('{"web_permission":"deny"}')
            with ThreadPoolExecutor(max_workers=8) as pool:
                values = list(pool.map(lambda _: load_config(temp), range(32)))
            self.assertTrue(all(value == values[0] for value in values))
            self.assertEqual(values[0]['harness']['web_permission'], 'deny')
            self.assertEqual(check_config(Path(temp) / 'server.json'), values[0])
            self.assertEqual(list(Path(temp).glob('*.tmp')), [])

    def test_exact_file_check_is_read_only_and_legacy_harness_remains_compatible(self):
        with tempfile.TemporaryDirectory() as temp:
            missing = Path(temp) / 'missing.json'
            with self.assertRaises(FileNotFoundError):
                check_config(missing)
            self.assertFalse(missing.exists())
        harness = defaults()['harness']
        del harness['upload_timeout_seconds']
        self.assertEqual(validate_harness(harness)['upload_timeout_seconds'], 900)

    def test_spreadsheet_parser_defaults_for_older_consolidated_configuration(self):
        with tempfile.TemporaryDirectory() as temp:
            value = defaults()
            self.assertEqual(value['uploads'].pop('spreadsheet_parser'), 'openpyxl')
            path = Path(temp) / 'server.json'
            raw = json.dumps(value)
            path.write_text(raw)
            self.assertEqual(load_config(temp)['uploads']['spreadsheet_parser'], 'openpyxl')
            self.assertNotIn('spreadsheet_parser', value['uploads'])
            self.assertEqual(path.read_text(), raw)

    def test_job_overlap_defaults_for_older_harness_and_stays_bounded(self):
        value = defaults()['harness']
        self.assertEqual(value.pop('max_parallel_jobs_per_model'), 4)
        self.assertEqual(validate_harness(value)['max_parallel_jobs_per_model'], 4)
        self.assertNotIn('max_parallel_jobs_per_model', value)
        for count in (1, 4, 16):
            value['max_parallel_jobs_per_model'] = count
            self.assertEqual(validate_harness(value)['max_parallel_jobs_per_model'], count)
        for count in (0, 17, True, 2.5, '4'):
            with self.subTest(count=count):
                value['max_parallel_jobs_per_model'] = count
                with self.assertRaisesRegex(ValueError, 'harness.max_parallel_jobs_per_model'):
                    validate_harness(value)

    def test_spreadsheet_parser_accepts_only_supported_readers(self):
        for parser in ('openpyxl', 'docling'):
            value = defaults()
            value['uploads']['spreadsheet_parser'] = parser
            self.assertEqual(validate_config(value)['uploads']['spreadsheet_parser'], parser)
        for parser in ('automatic', None, True, []):
            with self.subTest(parser=parser):
                value = defaults()
                value['uploads']['spreadsheet_parser'] = parser
                with self.assertRaisesRegex(ValueError, 'uploads.spreadsheet_parser'):
                    validate_config(value)

    def test_write_json_is_atomic_private_and_never_publishes_nan(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'private.json'
            write_json(path, {'word': 'réponse'})
            original = path.read_bytes()
            with self.assertRaises(ValueError):
                write_json(path, {'invalid': float('nan')})
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(Path(temp).glob('*.tmp')), [])
            with self.assertRaises(FileExistsError):
                write_json(path, {'replace': True}, overwrite=False)
            self.assertEqual(path.read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
