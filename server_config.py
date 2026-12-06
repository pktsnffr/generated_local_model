"""One validated server configuration, with a non-destructive legacy migration.

This module intentionally uses only the standard library: document/image worker
processes can read settings and write private JSON without importing networking.
"""
import copy
import json
import math
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit

DEFAULT_PATH = Path(__file__).with_name('server.json')
LEGACY_FILES = {'harness': 'harness.json', 'uploads': 'upload_settings.json',
                'images': 'image_generation.json'}
MAX_CONFIG_BYTES = 65536


def _shape(value, keys, label):
    if not isinstance(value, dict):
        raise ValueError(label + ' must be a JSON object')
    missing, unknown = set(keys) - set(value), set(value) - set(keys)
    if missing or unknown:
        details = []
        if missing:
            details.append('missing options: ' + ', '.join(sorted(missing)))
        if unknown:
            details.append('unknown options: ' + ', '.join(sorted(unknown)))
        raise ValueError(label + ' has ' + '; '.join(details))


def _integer(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'{label} must be an integer from {low} to {high}')


def _boolean(value, label):
    if type(value) is not bool:
        raise ValueError(label + ' must be a JSON boolean')


def _text(value, low, high, label):
    if (not isinstance(value, str) or not low <= len(value) <= high
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)):
        raise ValueError(f'{label} must be text of {low}–{high} characters without control characters')


def validate_harness(value):
    value = copy.deepcopy(value)
    if isinstance(value, dict):
        # This option was added before the configuration consolidation.
        value.setdefault('upload_timeout_seconds', 900)
        value.setdefault('max_parallel_jobs_per_model', 4)
    label = 'server.json.harness'
    _shape(value, {'enabled', 'web_permission', 'max_tool_rounds', 'max_parallel_jobs_per_model', 'upload_timeout_seconds',
                   'max_pages', 'max_chars_per_page', 'context_chars', 'satellite'}, label)
    _boolean(value['enabled'], label + '.enabled')
    if value['web_permission'] not in ('ask', 'allow', 'deny'):
        raise ValueError(label + '.web_permission must be ask, allow, or deny')
    for key, low, high in [('max_tool_rounds', 1, 16), ('max_parallel_jobs_per_model', 1, 16), ('max_pages', 1, 5),
                           ('max_chars_per_page', 200, 12000), ('context_chars', 800, 24000),
                           ('upload_timeout_seconds', 1, 3600)]:
        _integer(value[key], low, high, label + '.' + key)
    remote = value['satellite']
    label += '.satellite'
    _shape(remote, {'endpoint', 'port', 'ssh_target', 'auto_provision',
                    'install_dependencies', 'timeout_seconds'}, label)
    for key in ('auto_provision', 'install_dependencies'):
        _boolean(remote[key], label + '.' + key)
    _integer(remote['port'], 1, 65535, label + '.port')
    _text(remote['endpoint'], 1, 2048, label + '.endpoint')
    try:
        endpoint = urlsplit(remote['endpoint'])
        valid = (endpoint.scheme == 'tcp' and endpoint.hostname and endpoint.port == remote['port']
                 and not any((endpoint.path, endpoint.username, endpoint.password,
                              endpoint.query, endpoint.fragment)))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(label + '.endpoint must be tcp://host:port matching satellite.port')
    if (not isinstance(remote['ssh_target'], str)
            or not re.fullmatch(r'[a-zA-Z0-9_.-]+@[a-zA-Z0-9_.-]+', remote['ssh_target'])):
        raise ValueError(label + '.ssh_target must be user@hostname')
    timeout = remote['timeout_seconds']
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 1 <= timeout <= 180:
        raise ValueError(label + '.timeout_seconds must be 1–180 seconds')
    return value


def validate_uploads(value):
    value = copy.deepcopy(value)
    if isinstance(value, dict):
        value.setdefault('spreadsheet_parser', 'openpyxl')
        for key, default in {'table_max_rows':100000,'table_max_groups':1000,'analysis_timeout_seconds':30,
                'document_images':True,'document_max_images':12,'document_image_budget_bytes':16777216,
                'document_image_scale':1.0}.items():
            value.setdefault(key,default)
    label = 'server.json.uploads'
    bounds = {'max_file_bytes': (1024, 64 * 1024**2), 'max_batch_files': (1, 100),
              'max_batch_bytes': (1024, 256 * 1024**2), 'max_text_chars': (1000, 1000000),
              'context_chars': (500, 16000), 'max_image_side': (256, 4096),
              'max_image_pixels': (1000000, 50000000), 'conversion_timeout_seconds': (1, 600),
              'table_max_rows':(1,1000000),'table_max_groups':(1,10000),'analysis_timeout_seconds':(1,300),
              'document_max_images':(1,32),'document_image_budget_bytes':(1048576,67108864)}
    _shape(value, {*bounds, 'spreadsheet_parser', 'docling_ocr', 'allow_model_downloads', 'docling_artifacts_path',
                   'document_images','document_image_scale'}, label)
    for key, (low, high) in bounds.items():
        _integer(value[key], low, high, label + '.' + key)
    for key in ('docling_ocr', 'allow_model_downloads','document_images'):
        _boolean(value[key], label + '.' + key)
    scale=value['document_image_scale']
    if type(scale) not in (int,float) or not math.isfinite(scale) or not .5<=scale<=2:
        raise ValueError(label+'.document_image_scale must be a finite number from 0.5 to 2')
    if value['spreadsheet_parser'] not in ('openpyxl', 'docling'):
        raise ValueError(label + '.spreadsheet_parser must be openpyxl or docling')
    if value['docling_artifacts_path'] is not None:
        _text(value['docling_artifacts_path'], 1, 4096, label + '.docling_artifacts_path')
    return copy.deepcopy(value)


def validate_images(value):
    label = 'server.json.images'
    _shape(value, {'enabled', 'model', 'device', 'width', 'height', 'steps', 'guidance_scale',
                   'allow_downloads', 'timeout_seconds', 'route_explicit_prompts'}, label)
    for key in ('enabled', 'allow_downloads', 'route_explicit_prompts'):
        _boolean(value[key], label + '.' + key)
    _text(value['model'], 1, 300, label + '.model')
    if not isinstance(value['device'], str) or not re.fullmatch(r'cpu|mps|cuda:[0-9]+', value['device']):
        raise ValueError(label + '.device must be cpu, mps, or cuda:N')
    for key, low, high in [('width', 128, 1024), ('height', 128, 1024), ('steps', 1, 100),
                           ('timeout_seconds', 1, 1800)]:
        _integer(value[key], low, high, label + '.' + key)
    if value['width'] % 8 or value['height'] % 8:
        raise ValueError(label + '.width and .height must be multiples of eight')
    guidance = value['guidance_scale']
    if type(guidance) not in (int, float) or not math.isfinite(guidance) or not 0 <= guidance <= 30:
        raise ValueError(label + '.guidance_scale must be a finite number from 0 to 30')
    return copy.deepcopy(value)


def validate_config(value):
    _shape(value, {'schema_version', 'harness', 'uploads', 'images'}, 'server.json')
    if type(value['schema_version']) is not int or value['schema_version'] != 1:
        raise ValueError('server.json.schema_version must be 1')
    return {'schema_version': 1, 'harness': validate_harness(value['harness']),
            'uploads': validate_uploads(value['uploads']), 'images': validate_images(value['images'])}


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON option: ' + key)
        result[key] = value
    return result


def _nonfinite(value):
    raise ValueError('Non-finite JSON number: ' + value)


def _read(path):
    path = Path(path).expanduser()
    try:
        with path.open('rb') as stream:
            raw = stream.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            raise ValueError('Configuration exceeds 64 KiB')
        return json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_nonfinite)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(str(path) + ': ' + str(exc)) from exc


def write_json(path, value, *, overwrite=True):
    """Publish complete JSON atomically; temporary files contain private state too."""
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8', newline='\n') as stream:
            os.chmod(temporary, 0o600)
            json.dump(value, stream, indent=2, ensure_ascii=False, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        if overwrite:
            os.replace(temporary, path)
        elif os.name == 'nt':
            # Unlike POSIX rename, Windows rename never replaces an existing file.
            os.rename(temporary, path)
        else:
            # Publish-if-absent without exposing partially written configuration.
            os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def defaults():
    return validate_config(_read(DEFAULT_PATH))


def check_config(path):
    """Validate an exact file; unlike load_config, this never creates or migrates it."""
    return validate_config(_read(path))


def _merge(base, override):
    if not isinstance(override, dict):
        return copy.deepcopy(override)
    merged = copy.deepcopy(base)
    if not isinstance(merged, dict):
        merged = {}
    for key, value in override.items():
        merged[key] = _merge(merged[key], value) if key in merged else copy.deepcopy(value)
    return merged


def load_config(state_dir):
    """Create once from defaults/legacy settings; an existing server.json always wins."""
    root = Path(state_dir).expanduser()
    path = root / 'server.json'
    if path.exists():
        return check_config(path)
    value = defaults()
    for name, filename in LEGACY_FILES.items():
        legacy = root / filename
        if legacy.exists():
            value[name] = _merge(value[name], _read(legacy))
    value = validate_config(value)
    try:
        write_json(path, value, overwrite=False)
    except FileExistsError:
        # Another launcher completed migration while this process read old files.
        return check_config(path)
    return value


def section(state_dir, name):
    if name not in LEGACY_FILES:
        raise ValueError('Unknown server configuration section: ' + str(name))
    return load_config(state_dir)[name]


def format_config(path):
    """Validate first, then write stable two-space JSON without changing settings."""
    path = Path(path).expanduser()
    value = check_config(path)
    def ordered(item, template):
        if isinstance(item, dict):
            return {key: ordered(item[key], template[key]) for key in template}
        return item
    value = ordered(value, defaults())
    write_json(path, value)
    return value
