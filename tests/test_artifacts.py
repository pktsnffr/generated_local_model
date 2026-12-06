"""Real generated files round-trip without executing model-provided content."""
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET
import zipfile

from openpyxl import load_workbook
from PIL import Image
import artifacts
from artifacts import ArtifactStore

try:
    from docx import Document
except ImportError:
    Document = None


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = ArtifactStore(self.temporary.name)

    def create(self, value):
        descriptor = self.store.create(value)
        path, resolved = self.store.resolve(descriptor['id'])
        self.assertEqual(descriptor, resolved)
        self.assertEqual(descriptor['size_bytes'], path.stat().st_size)
        self.assertEqual(descriptor['sha256'], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertIsNotNone(datetime.fromisoformat(descriptor['created_at']).tzinfo)
        self.assertEqual(descriptor['url'], '/artifacts/' + descriptor['id'])
        if os.name != 'nt':
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        return path, descriptor

    def test_source_and_markdown_are_exact_text_and_never_executed(self):
        marker = Path(self.temporary.name) / 'must-not-exist'
        content = 'from pathlib import Path\nPath(' + repr(str(marker)) + ').write_text("executed")\n'
        path, _ = self.create({'name': 'analysis.py', 'text': content})
        self.assertEqual(path.read_text(), content)
        self.assertFalse(marker.exists())
        for name in ('report.md', 'script.ps1', 'query.sql', 'Dockerfile'):
            path, descriptor = self.create({'name': name, 'text': 'é <data>\n  indentation\n'})
            self.assertEqual(path.read_text(), 'é <data>\n  indentation\n')
            self.assertEqual(descriptor['name'], name)

    def test_json_and_csv_round_trip(self):
        value = {'name': 'München', 'values': [42, None, True, {'quoted': 'a,"b"\nc'}]}
        path, descriptor = self.create({'name': 'data.json', 'data': value})
        self.assertEqual(json.loads(path.read_text()), value)
        self.assertEqual(descriptor['mime_type'], 'application/json')
        rows = [['label', 'value'], ['a,"b"\nc', 42], ['=SUM(A1:A2)', None]]
        path, descriptor = self.create({'name': 'report.csv', 'rows': rows})
        with path.open(newline='') as stream: read = list(csv.reader(stream))
        self.assertEqual(read, [['label', 'value'], ['a,"b"\nc', '42'], ['=SUM(A1:A2)', '']])
        self.assertEqual(descriptor['mime_type'], 'text/csv')

    @staticmethod
    def document():
        return {'title': 'Quarterly report', 'blocks': [
            {'type': 'heading', 'text': 'Findings', 'level': 1},
            {'type': 'paragraph', 'text': 'Revenue < target & rising.\nSecond line\twith a tab.'},
            {'type': 'table', 'rows': [['Item', 'Value'], ['Revenue', 42], ['Ragged row']]},
        ]}

    def test_docx_has_valid_xml_relationships_styles_and_table_structure(self):
        path, descriptor = self.create({'name': 'report.docx', 'document': self.document()})
        self.assertIn('wordprocessingml.document', descriptor['mime_type'])
        with zipfile.ZipFile(path) as archive:
            self.assertIn('[Content_Types].xml', archive.namelist())
            for name in archive.namelist():
                ET.fromstring(archive.read(name))
                self.assertNotIn('vba', name.lower())
            document = ET.fromstring(archive.read('word/document.xml'))
            namespace = {'w': artifacts.W}
            self.assertEqual(len(document.findall('.//w:tr', namespace)), 3)
            self.assertEqual(len(document.findall('.//w:tc', namespace)), 6)
            texts = ''.join(document.itertext())
            self.assertIn('Revenue < target & rising.', texts)
            self.assertIn('Quarterly report', texts)
            self.assertTrue(document.findall('.//w:br', namespace))
            self.assertTrue(document.findall('.//w:tab', namespace))

    @unittest.skipIf(Document is None, 'Optional python-docx parser is unavailable')
    def test_docx_opens_in_an_independent_document_parser(self):
        path, _ = self.create({'name': 'report.docx', 'document': self.document()})
        document = Document(path)
        self.assertEqual(document.paragraphs[0].text, 'Quarterly report')
        self.assertEqual(document.paragraphs[1].text, 'Findings')
        self.assertEqual(document.paragraphs[2].text, 'Revenue < target & rising.\nSecond line\twith a tab.')
        self.assertEqual(document.tables[0].cell(1, 1).text, '42')
        self.assertEqual(document.tables[0].cell(2, 1).text, '')

    def test_xlsx_round_trip_preserves_formulas_as_literal_strings(self):
        rows = [['Metric', 'Value'], ['Revenue', 42], ['Formula text', '=SUM(B2:B2)'],
                ['Other strings', '+1'], ['Identifier', '0000123'], ['Unicode', 'München'], ['Boolean', True]]
        path, descriptor = self.create({'name': 'budget.xlsx', 'sheets': [{'name': 'Budget', 'rows': rows}]})
        self.assertIn('spreadsheetml.sheet', descriptor['mime_type'])
        for data_only in (False, True):
            workbook = load_workbook(path, data_only=data_only)
            try:
                sheet = workbook['Budget']
                self.assertEqual(list(sheet.values), [tuple(row) for row in rows])
                self.assertEqual(sheet['B3'].data_type, 's')
                self.assertEqual(sheet.freeze_panes, 'A2')
                self.assertTrue(sheet['A1'].font.bold)
            finally:
                workbook.close()

    def test_existing_png_registry_is_upgraded_without_moving_the_image(self):
        identifier = 'a' * 32
        folder = self.store.root / identifier
        folder.mkdir(mode=0o700)
        image = folder / 'image.png'
        Image.new('RGB', (16, 16), 'navy').save(image)
        legacy = dict(id=identifier, name='generated-' + identifier + '.png', url='/artifacts/' + identifier,
                      width=16, height=16, seed=42, model='fixture')
        (folder / 'artifact.json').write_text(json.dumps(legacy))
        path, descriptor = self.store.resolve(identifier)
        self.assertEqual(path, image)
        self.assertEqual(descriptor['kind'], 'image')
        self.assertEqual(descriptor['mime_type'], 'image/png')
        self.assertEqual(descriptor['sha256'], hashlib.sha256(image.read_bytes()).hexdigest())
        self.assertEqual(descriptor['seed'], 42)
        self.assertEqual(json.loads((folder / 'artifact.json').read_text()), descriptor)

    def test_repeated_names_are_immutable_and_survive_a_new_store(self):
        path, first = self.create({'name': 'notes.md', 'text': 'first'})
        _, second = self.create({'name': 'notes.md', 'text': 'second'})
        self.assertNotEqual(first['id'], second['id'])
        reopened = ArtifactStore(self.temporary.name)
        self.assertEqual(reopened.resolve(first['id'])[0].read_text(), 'first')
        self.assertEqual(reopened.resolve(second['id'])[0].read_text(), 'second')
        self.assertEqual(path.read_text(), 'first')

    def test_bad_names_extensions_and_ambiguous_payloads_are_rejected(self):
        for name in ('../x.py', '/tmp/x.py', 'C:\\x.py', '.hidden.py', 'NUL.txt', 'report?.md',
                     'bad|name.py', 'file.txt ', 'a' * 161 + '.txt', 'bad\x00.py', 'binary.exe'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.store.create({'name': name, 'text': 'data'})
        for value in ({'name': 'x.py'}, {'name': 'x.py', 'text': 'x', 'rows': [[1]]},
                      {'name': 'x.json', 'text': '{}'}, {'name': 'x.md', 'text': 'x', 'shell': 'run'}):
            with self.subTest(value=value), self.assertRaises(ValueError): self.store.create(value)
        self.assertEqual(list(self.store.root.iterdir()), [])

    def test_nonfinite_deep_cyclic_oversized_or_nonjson_content_is_rejected(self):
        cycle = []; cycle.append(cycle)
        deep = 'end'
        for _ in range(34): deep = [deep]
        for value in (float('nan'), float('inf'), cycle, deep, {1: 'non-string key'}, {'bad': object()}):
            with self.subTest(value=type(value).__name__), self.assertRaises(ValueError):
                self.store.create({'name': 'x.json', 'data': value})
        with self.assertRaisesRegex(ValueError, '2 MiB'):
            self.store.create({'name': 'x.txt', 'text': 'x' * artifacts.MAX_REQUEST_BYTES})

    def test_table_workbook_and_document_limits_are_enforced(self):
        invalid = [
            {'name': 'x.csv', 'rows': []},
            {'name': 'x.csv', 'rows': [[0] * 101]},
            {'name': 'x.csv', 'rows': [[0]] * 10001},
            {'name': 'x.csv', 'rows': [[0] * 100] * 501},
            {'name': 'x.xlsx', 'sheets': [{'name': 'data', 'rows': [[{'nested': 'invalid'}]]}]},
            {'name': 'x.xlsx', 'sheets': [{'name': 'bad/name', 'rows': [[1]]}]},
            {'name': 'x.xlsx', 'sheets': [{'name': 'Data', 'rows': [[1]]}, {'name': 'data', 'rows': [[2]]}]},
            {'name': 'x.xlsx', 'sheets': [{'name': 'Data', 'rows': [['bad\x00text']]}]},
            {'name': 'x.xlsx', 'sheets': [{'name': 'Data', 'rows': [['x' * 32768]]}]},
            {'name': 'x.xlsx', 'sheets': [{'name': 'Data', 'rows': [[1234567890123456]]}]},
            {'name': 'x.docx', 'document': {'blocks': [{'type': 'heading', 'text': 'Title', 'level': 7}]}},
            {'name': 'x.docx', 'document': {'blocks': [{'type': 'paragraph', 'text': 'bad\x00text'}]}},
            {'name': 'x.docx', 'document': {'blocks': [{'type': 'image', 'path': '/private'}]}},
        ]
        for value in invalid:
            with self.subTest(value=value['name']), self.assertRaises(ValueError): self.store.create(value)

    def test_output_size_and_metadata_failure_do_not_publish_partial_files(self):
        with patch.object(artifacts, 'MAX_OUTPUT_BYTES', 4), self.assertRaisesRegex(ValueError, '16 MiB'):
            self.store.create({'name': 'x.txt', 'text': 'too large'})
        self.assertEqual(list(self.store.root.iterdir()), [])
        with patch.object(self.store, '_metadata', side_effect=OSError('disk failed')), self.assertRaises(OSError):
            self.store.create({'name': 'x.txt', 'text': 'content'})
        self.assertEqual(list(self.store.root.iterdir()), [])

    def test_registry_rejects_unknown_ids_tampered_sizes_and_traversal_metadata(self):
        for value in ('../outside', 'a' * 31, 'z' * 32, None):
            with self.assertRaises(ValueError): self.store.resolve(value)
        path, descriptor = self.create({'name': 'notes.md', 'text': 'known content'})
        path.write_text('changed')
        with self.assertRaises(ValueError): self.store.resolve(descriptor['id'])
        descriptor['name'] = '../../outside.txt'
        (path.parent / 'artifact.json').write_text(json.dumps(descriptor))
        with self.assertRaises(ValueError): self.store.resolve(descriptor['id'])

    @unittest.skipIf(os.name == 'nt', 'Symlink fixture requires POSIX')
    def test_symlinked_artifact_file_and_directory_are_rejected(self):
        path, descriptor = self.create({'name': 'notes.md', 'text': 'content'})
        alternate = Path(self.temporary.name) / 'outside.txt'; alternate.write_text('outside')
        path.unlink(); path.symlink_to(alternate)
        with self.assertRaises(ValueError): self.store.resolve(descriptor['id'])
        folder = path.parent
        moved = folder.with_name('moved'); folder.rename(moved); folder.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(ValueError): self.store.resolve(descriptor['id'])

    def test_parallel_file_generation_has_independent_artifact_ids(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda n: self.store.create({'name': 'notes.md', 'text': str(n)}), range(12)))
        self.assertEqual(len({result['id'] for result in results}), 12)
        self.assertEqual([self.store.resolve(result['id'])[0].read_text() for result in results], list(map(str, range(12))))


if __name__ == '__main__': unittest.main()
