"""Bounded local file generation and one registry for downloadable model outputs.

Only structured data is rendered. Source files are saved as text, spreadsheet
strings remain strings, and the renderer never opens model-supplied local paths.
"""
import copy
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import uuid
from xml.etree import ElementTree as ET
import zipfile

from server_config import write_json

MAX_REQUEST_BYTES = 2 * 1024 ** 2
MAX_OUTPUT_BYTES = 16 * 1024 ** 2
MAX_CELLS = 50000
MAX_ROWS = 10000
MAX_COLUMNS = 100
MAX_SHEETS = 16
TEXT_EXTENSIONS = {
    '.txt', '.md', '.py', '.js', '.ts', '.tsx', '.jsx', '.c', '.cpp', '.h', '.hpp',
    '.rs', '.go', '.java', '.cs', '.rb', '.sh', '.ps1', '.sql', '.html', '.css',
    '.xml', '.yaml', '.yml', '.toml', '.ini', '.r', '.swift', '.kt', '.lua', '.log', '.tex',
}
MIME_TYPES = {
    '.json': 'application/json', '.csv': 'text/csv', '.md': 'text/markdown',
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    '.png': 'image/png',
}

CREATE_ARTIFACT_TOOL = {'type': 'function', 'function': {
    'name': 'create_artifact',
    'description': ('Create a downloadable local file. Supply name plus exactly one payload: text for source/Markdown; '
        'data for JSON; rows for CSV; document={title?,blocks:[{type:heading|paragraph,text,level?}|{type:table,rows}]} '
        'for DOCX; sheets=[{name,rows}] for XLSX. Use literal values, not formulas. Code is saved, never executed.'),
    'parameters': {'type': 'object', 'properties': {
        'name': {'type': 'string', 'description': 'Download filename, e.g. report.docx, budget.xlsx, analysis.py.'},
        'text': {'type': 'string'}, 'data': {},
        'rows': {'type': 'array', 'items': {'type': 'array'}},
        'document': {'type': 'object'},
        'sheets': {'type': 'array', 'items': {'type': 'object'}},
    }, 'required': ['name'], 'additionalProperties': False},
}}

ARTIFACT_INSTRUCTIONS = '''Use create_artifact when the user requests a downloadable code, document,
spreadsheet or data file. First inspect relevant uploads and web evidence, then
write the requested file. Put actual file content in the tool arguments, without
surrounding code fences. DOCX blocks support headings, paragraphs and tables;
XLSX sheets contain literal values (formula-like strings are not evaluated).
Report the returned artifact; never claim to have created a file without it.
'''


def _extension(name):
    return Path(name).suffix.lower() or ('.txt' if name in ('Dockerfile', 'Makefile') else '')


def _name(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 160 or value.startswith('.')
            or value[-1:] in (' ', '.') or any(c in value for c in '/\\:<>"|?*')
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 or 0xD800 <= ord(c) <= 0xDFFF for c in value)
            or re.fullmatch(r'(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?', value, re.I)):
        raise ValueError('Use a plain filename without directories, control characters or reserved names')
    return value


def _json_bytes(value):
    """Bound depth/node count before JSON serialization can recurse or allocate freely."""
    stack = [(value, 0)]
    count = 0
    while stack:
        item, depth = stack.pop()
        count += 1
        if depth > 32 or count > 100000:
            raise ValueError('Artifact data exceeds nesting or item limits')
        if item is None or type(item) in (str, bool, int):
            continue
        if type(item) is float:
            if not math.isfinite(item): raise ValueError('Artifact numbers must be finite')
        elif type(item) is list:
            if count + len(stack) + len(item) > 100000: raise ValueError('Artifact exceeds item limits')
            stack.extend((v, depth + 1) for v in item)
        elif type(item) is dict:
            if count + len(stack) + len(item) > 100000: raise ValueError('Artifact exceeds item limits')
            if any(type(k) is not str for k in item): raise ValueError('JSON object keys must be strings')
            stack.extend((v, depth + 1) for v in item.values())
        else:
            raise ValueError('Artifact content must contain only JSON-compatible values')
    try:
        data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError('Invalid artifact JSON data') from exc
    if len(data) > MAX_REQUEST_BYTES:
        raise ValueError('Artifact request exceeds 2 MiB')
    return data


def _text(value, limit=MAX_REQUEST_BYTES):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError('Invalid or oversized text value')
    # XML 1.0 cannot represent these characters in DOCX/XLSX packages.
    if any((ord(c) < 32 and c not in '\t\n\r') or 0xD800 <= ord(c) <= 0xDFFF
           or ord(c) & 0xFFFF in (0xFFFE, 0xFFFF) for c in value):
        raise ValueError('Text contains unsupported control characters')
    return value


def _rows(value, counter, spreadsheet=False):
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_ROWS:
        raise ValueError('Tables need 1–10000 rows')
    for row in value:
        if not isinstance(row, list) or not 1 <= len(row) <= MAX_COLUMNS:
            raise ValueError('Rows need 1–100 cells')
        counter[0] += len(row)
        if counter[0] > MAX_CELLS: raise ValueError('Artifact exceeds 50000 cells')
        for item in row:
            if type(item) not in (str, bool, int, float, type(None)):
                raise ValueError('Cells must be text, numbers, booleans or null')
            if isinstance(item, str): _text(item, 32767)
            if type(item) is float and not math.isfinite(item): raise ValueError('Cells must contain finite numbers')
            if spreadsheet and type(item) is int and abs(item) > 999999999999999:
                raise ValueError('Write integers over 15 digits as text to preserve spreadsheet precision')
    return value


W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
ET.register_namespace('w', W)


def _w(parent, tag, attrs=None, text=None):
    element = ET.SubElement(parent, '{' + W + '}' + tag,
        {'{' + W + '}' + key: str(value) for key, value in (attrs or {}).items()})
    element.text = text
    return element


def _paragraph(parent, text, style=None, bold=False):
    paragraph = _w(parent, 'p')
    if style: _w(_w(paragraph, 'pPr'), 'pStyle', {'val': style})
    run = _w(paragraph, 'r')
    if bold: _w(_w(run, 'rPr'), 'b')
    # Word uses explicit elements for line breaks and tabs rather than HTML.
    for part in re.split('(\n|\t)', text.replace('\r\n', '\n').replace('\r', '\n')):
        if part == '\n': _w(run, 'br')
        elif part == '\t': _w(run, 'tab')
        else:
            element = _w(run, 't', text=part)
            element.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')


def _xml(element):
    return ET.tostring(element, encoding='utf-8', xml_declaration=True)


def _docx(value):
    if not isinstance(value, dict) or set(value) - {'title', 'blocks'} or 'blocks' not in value:
        raise ValueError('DOCX needs document={title?,blocks:[...]}')
    blocks = value['blocks']
    if not isinstance(blocks, list) or len(blocks) > 2000:
        raise ValueError('DOCX supports at most 2000 blocks')
    document = ET.Element('{' + W + '}document')
    body = _w(document, 'body')
    if 'title' in value: _paragraph(body, _text(value['title'], 500), 'Title')
    cells = [0]
    for block in blocks:
        if not isinstance(block, dict): raise ValueError('Invalid document block')
        kind = block.get('type')
        if kind in ('paragraph', 'heading'):
            allowed = {'type', 'text', 'level'} if kind == 'heading' else {'type', 'text'}
            if set(block) - allowed or 'text' not in block: raise ValueError('Invalid text block')
            level = block.get('level', 1)
            if kind == 'heading' and (type(level) is not int or not 1 <= level <= 6):
                raise ValueError('Heading level must be 1–6')
            _paragraph(body, _text(block['text']), 'Heading' + str(level) if kind == 'heading' else None)
        elif kind == 'table' and set(block) == {'type', 'rows'}:
            rows = _rows(block['rows'], cells)
            columns = max(map(len, rows))
            table = _w(body, 'tbl')
            _w(_w(table, 'tblPr'), 'tblStyle', {'val': 'TableGrid'})
            grid = _w(table, 'tblGrid')
            for _ in range(columns): _w(grid, 'gridCol', {'w': 9000 // columns})
            for index, row in enumerate(rows):
                tr = _w(table, 'tr')
                for item in row + [None] * (columns - len(row)):
                    _paragraph(_w(tr, 'tc'), '' if item is None else str(item), bold=index == 0)
        else:
            raise ValueError('Supported DOCX blocks are paragraph, heading and table')
    page = _w(body, 'sectPr')
    _w(page, 'pgSz', {'w': 12240, 'h': 15840})
    _w(page, 'pgMar', {'top': 1440, 'right': 1440, 'bottom': 1440, 'left': 1440})
    styles = ET.Element('{' + W + '}styles')
    for name, size in [('Normal', 22), ('Title', 36)] + [('Heading' + str(n), 32 - n * 2) for n in range(1, 7)]:
        style = _w(styles, 'style', {'type': 'paragraph', 'styleId': name})
        if name == 'Normal': style.set('{' + W + '}default', '1')
        _w(style, 'name', {'val': name})
        if name != 'Normal': _w(style, 'basedOn', {'val': 'Normal'})
        properties = _w(style, 'rPr')
        _w(properties, 'rFonts', {'ascii': 'Calibri', 'hAnsi': 'Calibri'})
        _w(properties, 'sz', {'val': size})
        if name.startswith('Heading'): _w(properties, 'b')
    table_style = _w(styles, 'style', {'type': 'table', 'styleId': 'TableGrid'})
    borders = _w(_w(table_style, 'tblPr'), 'tblBorders')
    for side in ('top', 'left', 'bottom', 'right', 'insideH', 'insideV'):
        _w(borders, side, {'val': 'single', 'sz': 4, 'color': 'B7B7B7'})
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
            '</Types>')
        archive.writestr('_rels/.rels', '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            '</Relationships>')
        archive.writestr('word/_rels/document.xml.rels', '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '</Relationships>')
        archive.writestr('word/document.xml', _xml(document))
        archive.writestr('word/styles.xml', _xml(styles))
    return output.getvalue()


def _xlsx(sheets):
    if not isinstance(sheets, list) or not 1 <= len(sheets) <= MAX_SHEETS:
        raise ValueError('XLSX needs 1–16 sheets')
    cells = [0]
    names = set()
    for sheet in sheets:
        if not isinstance(sheet, dict) or set(sheet) != {'name', 'rows'}:
            raise ValueError('Each sheet needs name and rows')
        name = sheet['name']
        if (not isinstance(name, str) or not 1 <= len(name) <= 31 or name[0] == "'" or name[-1] == "'"
                or re.search(r'[\\/*?:\[\]]', name) or name.casefold() in names):
            raise ValueError('Sheet names must be unique, 1–31 characters, without Excel reserved characters')
        _text(name, 31)
        names.add(name.casefold())
        _rows(sheet['rows'], cells, spreadsheet=True)
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font
    workbook = Workbook(write_only=True)
    header_font = Font(bold=True)
    try:
        for sheet in sheets:
            worksheet = workbook.create_sheet(sheet['name'])
            worksheet.freeze_panes = 'A2'
            for index, row in enumerate(sheet['rows']):
                values = []
                for item in row:
                    cell = WriteOnlyCell(worksheet, value=item)
                    # openpyxl recognizes '=' as a formula by default; preserve it as text.
                    if isinstance(item, str): cell.data_type = 's'
                    if index == 0: cell.font = header_font
                    values.append(cell)
                worksheet.append(values)
        output = io.BytesIO()
        workbook.save(output)
        return output.getvalue()
    finally:
        workbook.close()


def _render(value):
    if not isinstance(value, dict) or set(value) - {'name', 'text', 'data', 'rows', 'document', 'sheets'}:
        raise ValueError('Invalid artifact request')
    _json_bytes(value)
    name = _name(value.get('name'))
    extension = _extension(name)
    field = ('text' if extension in TEXT_EXTENSIONS else
        {'.json': 'data', '.csv': 'rows', '.docx': 'document', '.xlsx': 'sheets'}.get(extension))
    if not field: raise ValueError('Unsupported generated file type')
    if set(value) != {'name', field}: raise ValueError('Use exactly name and ' + field + ' for this file type')
    if field == 'text': data = _text(value[field]).encode('utf-8')
    elif field == 'data': data = (json.dumps(value[field], ensure_ascii=False, allow_nan=False, indent=2) + '\n').encode('utf-8')
    elif field == 'rows':
        rows = _rows(value[field], [0])
        output = io.StringIO(newline='')
        csv.writer(output).writerows(rows)
        data = output.getvalue().encode('utf-8')
    elif field == 'document': data = _docx(value[field])
    else: data = _xlsx(value[field])
    if len(data) > MAX_OUTPUT_BYTES: raise ValueError('Generated file exceeds 16 MiB')
    return name, extension, data


class ArtifactStore:
    """A metadata-last commit makes incomplete generations invisible to downloads."""
    def __init__(self, state_dir):
        self.root = Path(state_dir) / 'generated'
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    @property
    def tools(self):
        return [copy.deepcopy(CREATE_ARTIFACT_TOOL)]

    @staticmethod
    def _identifier(value):
        if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{32}', value):
            raise ValueError('Invalid artifact ID')
        return value

    def _folder(self, identifier):
        folder = self.root / self._identifier(identifier)
        if folder.is_symlink(): raise ValueError('Invalid artifact directory')
        return folder

    @staticmethod
    def _metadata(folder, value):
        write_json(folder / 'artifact.json',value)

    def create(self, value):
        name, extension, data = _render(value)
        identifier = uuid.uuid4().hex
        folder = self._folder(identifier)
        folder.mkdir(mode=0o700)
        try:
            # Keep JSON payloads distinct from the registry's artifact.json metadata.
            target = folder / ('content' + extension)
            with target.open('xb') as output:
                os.chmod(target, 0o600)
                output.write(data); output.flush(); os.fsync(output.fileno())
            descriptor = {'id': identifier, 'name': name, 'url': '/artifacts/' + identifier,
                'mime_type': MIME_TYPES.get(extension, 'text/plain'), 'size_bytes': len(data),
                'sha256': hashlib.sha256(data).hexdigest(), 'kind': 'file', 'format': extension[1:],
                'created_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
            self._metadata(folder, descriptor)
            return descriptor
        except Exception:
            shutil.rmtree(folder)
            raise

    def register_image(self, value):
        """Enrich existing ImageManager PNG metadata without moving legacy files."""
        if not isinstance(value, dict): raise ValueError('Invalid image artifact')
        identifier = self._identifier(value.get('id'))
        folder = self._folder(identifier)
        target = folder / 'image.png'
        name = _name(value.get('name', 'generated-' + identifier + '.png'))
        if _extension(name) != '.png' or target.is_symlink() or not target.is_file():
            raise ValueError('Unknown image artifact')
        size = target.stat().st_size
        if not 8 <= size <= MAX_OUTPUT_BYTES: raise ValueError('Invalid image artifact size')
        digest = hashlib.sha256()
        with target.open('rb') as stream:
            if stream.read(8) != b'\x89PNG\r\n\x1a\n': raise ValueError('Invalid image artifact')
            stream.seek(0)
            for block in iter(lambda: stream.read(65536), b''): digest.update(block)
        descriptor = {key: value[key] for key in ('model', 'seed', 'width', 'height') if key in value}
        descriptor.update(id=identifier, name=name, url='/artifacts/' + identifier, mime_type='image/png',
            size_bytes=size, sha256=digest.hexdigest(), kind='image', format='png',
            created_at=value.get('created_at', datetime.now(timezone.utc).isoformat(timespec='seconds')))
        self._metadata(folder, descriptor)
        return descriptor

    def resolve(self, identifier):
        folder = self._folder(identifier)
        metadata = folder / 'artifact.json'
        if metadata.is_symlink(): raise ValueError('Invalid artifact metadata')
        try:
            with metadata.open('rb') as stream: raw = stream.read(65537)
            if len(raw) > 65536: raise ValueError('Invalid artifact metadata size')
            descriptor = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise ValueError('Unknown artifact') from exc
        if not isinstance(descriptor, dict) or descriptor.get('id') != identifier:
            raise ValueError('Invalid artifact metadata')
        name = _name(descriptor.get('name'))
        extension = _extension(name)
        if extension == '.png':
            if descriptor.get('sha256') is None: descriptor = self.register_image(descriptor)
            target = folder / 'image.png'
        elif extension in TEXT_EXTENSIONS or extension in ('.json', '.csv', '.docx', '.xlsx'):
            target = folder / ('content' + extension)
        else:
            raise ValueError('Invalid artifact type')
        if (target.is_symlink() or not target.is_file() or type(descriptor.get('size_bytes')) is not int
                or not 0 <= descriptor['size_bytes'] <= MAX_OUTPUT_BYTES
                or target.stat().st_size != descriptor['size_bytes']
                or not isinstance(descriptor.get('sha256'), str)
                or not re.fullmatch(r'[a-f0-9]{64}', descriptor['sha256'])):
            raise ValueError('Artifact is missing or invalid')
        descriptor['mime_type'] = MIME_TYPES.get(extension, 'text/plain')
        descriptor['url'] = '/artifacts/' + identifier
        descriptor['kind'] = 'image' if extension == '.png' else 'file'
        return target, descriptor
