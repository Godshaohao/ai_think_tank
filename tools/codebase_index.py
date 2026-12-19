#!/usr/bin/env python3
"""Build and query a read-only index of static Python source evidence."""
import argparse
import ast
from collections import Counter, defaultdict
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import stat
import sys

SCHEMA_VERSION = 1
PARSER = f'python-ast/{sys.version_info.major}.{sys.version_info.minor}'
EXCLUDED = {
    '__pycache__', 'node_modules', 'vendor', 'third_party', 'venv', 'site-packages',
    'dist', 'build', 'target', 'generated', 'project_bundle',
}
SENSITIVE_NAMES = {
    'credentials', 'secrets', 'secret', 'private_key', 'private_keys', 'api_key', 'api_keys',
    'id_rsa', 'id_ed25519',
}
UNSUPPORTED = {'.js', '.mjs', '.cjs', '.jsx', '.ts', '.tsx', '.rs', '.tcl',
               '.json', '.toml', '.yml', '.yaml', '.ini', '.cfg'}
MAX_PYTHON_BYTES = 4 * 1024 * 1024
MAX_QUERY_BYTES = 4096


def denied_name(name):
    """Keep private folders, credentials and build output out of the scan."""
    lowered = name.lower()
    stem = Path(lowered).stem
    return ((lowered.startswith('.') and lowered != '.opencode')
            or lowered in EXCLUDED or stem in SENSITIVE_NAMES
            or lowered.startswith(('credentials.', 'secrets.', 'private_key.')))


def canonical_root(path):
    absolute = Path(os.path.abspath(path))
    resolved = absolute.resolve(strict=True)
    if resolved != absolute or not resolved.is_dir():
        raise ValueError('source root must be a directory with no symbolic link components')
    return resolved


def posix_span(node):
    return {'line': node.lineno, 'end_line': node.end_lineno}


def file_identity(relative):
    parts = list(PurePosixPath(relative).with_suffix('').parts)
    if len(parts) > 1 and parts[0] == 'src':
        parts.pop(0)
    if parts[-1] == '__init__':
        parts.pop()
    if not parts or not all(part.isidentifier() for part in parts):
        return None
    return '.'.join(parts)


def error_code(error):
    return type(error).__name__ if error.errno is None else f'errno:{error.errno}'


def read_source(name, directory_fd):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=directory_fd), 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('non_regular')
        return stream.read(MAX_PYTHON_BYTES + 1)


def snapshot(root, *, collect=None):
    records, exclusions = {}, Counter()

    def walk_error(error):
        path = PurePosixPath(error.filename).as_posix()
        records[path] = {'status': 'READ_ERROR', 'reason': error_code(error)}

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(root, flags)
    try:
        walker = os.fwalk('.', onerror=walk_error, follow_symlinks=False, dir_fd=root_fd)
        for current, dirs, files, directory_fd in walker:
            for names in (dirs, files):
                for name in sorted(names):
                    relative = (PurePosixPath(current) / name).as_posix()
                    if denied_name(name):
                        exclusions['filtered_name'] += 1
                    else:
                        try:
                            record = inspect_file(name, directory_fd, names is dirs)
                            if record is None:
                                continue
                            if record['status'] == 'OUT_OF_SCOPE':
                                exclusions['out_of_scope_type'] += 1
                            else:
                                raw = record.pop('source', None)
                                records[relative] = record
                                if raw is not None and collect is not None:
                                    collect(relative, raw)
                        except (OSError, ValueError) as error:
                            reason = error_code(error) if isinstance(error, OSError) else str(error)
                            records[relative] = {'status': 'READ_ERROR', 'reason': reason}
                    if names is dirs:
                        names.remove(name)
            dirs.sort()
    finally:
        os.close(root_fd)
    return dict(sorted(records.items())), dict(sorted(exclusions.items()))


def inspect_file(name, directory_fd, directory):
    mode = os.stat(name, dir_fd=directory_fd, follow_symlinks=False).st_mode
    if stat.S_ISLNK(mode):
        return {'status': 'SKIPPED_SYMLINK'}
    if directory and stat.S_ISDIR(mode):
        return None
    if not stat.S_ISREG(mode):
        return {'status': 'SKIPPED_SPECIAL'}
    suffix = Path(name).suffix.lower()
    if suffix in UNSUPPORTED:
        return {'status': 'UNSUPPORTED', 'extension': suffix}
    if suffix != '.py':
        return {'status': 'OUT_OF_SCOPE'}
    raw = read_source(name, directory_fd)
    if len(raw) > MAX_PYTHON_BYTES:
        return {'status': 'SKIPPED_SIZE_LIMIT'}
    return {'status': 'HASHED', 'sha256': sha256(raw).hexdigest(), 'source': raw}


class Extractor(ast.NodeVisitor):
    def __init__(self):
        self.scope = []
        self.symbols = []
        self.references = []

    def declaration(self, node, kind):
        qualified = '.'.join([*(name for name, _ in self.scope), node.name])
        self.symbols.append({'name': node.name, 'qualified_name': qualified, 'kind': kind,
                             'top_level': not self.scope, **posix_span(node)})
        self.scope.append((node.name, kind))
        self.generic_visit(node)
        self.scope.pop()

    def visit_ClassDef(self, node):
        self.declaration(node, 'class')

    def visit_FunctionDef(self, node):
        method = bool(self.scope and self.scope[-1][1] == 'class')
        self.declaration(node, 'method' if method else 'function')

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Import(self, node):
        for name in node.names:
            self.references.append({'kind': 'import', 'module': name.name,
                                    'alias': name.asname, **posix_span(name)})

    def visit_ImportFrom(self, node):
        for name in node.names:
            self.references.append({'kind': 'from_import', 'module': node.module or '',
                                    'level': node.level, 'member': name.name,
                                    'alias': name.asname, **posix_span(name)})

    def visit_Call(self, node):
        callee = node.func
        import_hint = isinstance(callee, ast.Name) and callee.id == '__import__'
        import_hint |= (isinstance(callee, ast.Attribute) and callee.attr == 'import_module'
                        and isinstance(callee.value, ast.Name) and callee.value.id == 'importlib')
        if import_hint:
            self.references.append({'kind': 'dynamic_import_syntax', **posix_span(node)})
        self.generic_visit(node)


def analyze(relative, source):
    try:
        tree = ast.parse(source, filename=relative)
        extractor = Extractor()
        extractor.visit(tree)
    except (SyntaxError, UnicodeError, ValueError, RecursionError) as error:
        return {'status': 'PARSE_ERROR', 'reason': type(error).__name__,
                'line': getattr(error, 'lineno', None)}
    order = lambda item: (item['line'], item['end_line'])
    return {'status': 'PARSED',
            'symbols': sorted(extractor.symbols, key=order),
            'references': sorted(extractor.references, key=order)}


def local_module(path, module, reference):
    level = reference.get('level', 0)
    target = reference['module']
    if not level:
        return target
    if not module:
        return None
    package = module if PurePosixPath(path).name == '__init__.py' else module.rpartition('.')[0]
    if not package:
        return None
    try:
        return importlib.util.resolve_name('.' * level + target, package)
    except ImportError:
        return None


def resolve_reference(path, reference, files, modules):
    if reference['kind'] == 'dynamic_import_syntax':
        return {'resolution': 'UNRESOLVED_DYNAMIC'}
    module = local_module(path, files[path]['module'], reference)
    if module is None:
        return {'resolution': 'UNRESOLVED_RELATIVE'}
    member = reference.get('member')
    if member == '*':
        return {'module_candidate': module, 'resolution': 'UNRESOLVED_WILDCARD'}
    base_candidates = modules.get(module, [])
    candidates = []
    for relative in base_candidates:
        symbols = files[relative].get('symbols', [])
        if not member:
            candidates.append({'file': relative})
        else:
            matches = [symbol for symbol in symbols if symbol['top_level'] and symbol['name'] == member]
            candidates.extend({'file': relative, 'symbol': symbol['qualified_name'],
                               'line': symbol['line']} for symbol in matches)
    if member:
        candidates.extend({'file': p} for p in modules.get(f'{module}.{member}', []))
    if len(candidates) == 1 and len(base_candidates) <= 1:
        return {'module_candidate': module, 'resolution': 'STATIC_LOCAL_CANDIDATE',
                'targets': candidates}
    if not candidates and len(base_candidates) == 1 and member:
        return {'module_candidate': module, 'resolution': 'UNRESOLVED_MEMBER',
                'targets': [{'file': base_candidates[0]}]}
    if candidates or len(base_candidates) > 1:
        return {'module_candidate': module, 'resolution': 'AMBIGUOUS_LOCAL',
                'targets': candidates or [{'file': rel} for rel in base_candidates]}
    return {'module_candidate': module, 'resolution': 'UNRESOLVED_MODULE'}


def fingerprint(value):
    payload = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'))
    return sha256(payload.encode('ascii')).hexdigest()


def build_index(root):
    root = canonical_root(root)
    analysis = {}

    def collect(relative, raw):
        analysis[relative] = analyze(relative, raw)

    files, exclusions = snapshot(root, collect=collect)
    source_fingerprint = fingerprint(files)
    modules = defaultdict(list)
    for path, parsed in analysis.items():
        module = file_identity(path)
        if module:
            modules[module].append(path)
        files[path].update(parsed, module=module)
    for path, data in files.items():
        for reference in data.get('references', []):
            reference.update(resolve_reference(path, reference, files, modules))
    return {
        'schema_version': SCHEMA_VERSION, 'workspace': str(root), 'parser': PARSER,
        'source_fingerprint': source_fingerprint, 'scope': {
            'parsed_extensions': ['.py'], 'unsupported_extensions': sorted(UNSUPPORTED),
            'module_layout': 'workspace root and src, without interpreter/package resolution',
            'symlinks': 'skipped', 'max_python_bytes': MAX_PYTHON_BYTES,
        },
        'coverage': {
            'statuses': dict(sorted(Counter(data['status'] for data in files.values()).items())),
            'exclusions': exclusions, 'empty': not analysis,
        },
        'files': files,
    }


def valid_relative(path):
    return (isinstance(path, str) and path != '.'
            and not PurePosixPath(path).is_absolute()
            and '..' not in PurePosixPath(path).parts
            and PurePosixPath(path).as_posix() == path)


def load_current_index(index_path):
    index = json.loads(Path(index_path).read_text(encoding='utf-8'))
    if (index.get('schema_version') != SCHEMA_VERSION or index.get('parser') != PARSER
            or not isinstance(index.get('files'), dict)
            or not all(valid_relative(path) for path in index['files'])):
        raise ValueError('invalid or incompatible index; rebuild before querying')
    try:
        root = canonical_root(index['workspace'])
        files, _ = snapshot(root)
    except (OSError, ValueError) as error:
        raise ValueError('STALE: indexed workspace missing or inaccessible; rebuild') from error
    if fingerprint(files) != index['source_fingerprint']:
        raise ValueError('STALE: source coverage or content changed; rebuild before querying')
    return index


def query_index(index, *, symbol=None, deps=None, rdeps=None, limit=25):
    files = index['files']
    target = deps if deps is not None else rdeps
    if target is not None and (not valid_relative(target) or target not in files):
        raise ValueError('dependency query requires an indexed relative path')
    declarations, references = [], []
    mode, value = ('symbol', symbol) if symbol is not None else (
        ('deps', deps) if deps is not None else ('rdeps', rdeps))
    for file, data in files.items():
        for declaration in data.get('symbols', []):
            if symbol in (declaration['name'], declaration['qualified_name']):
                declarations.append({'file': file, **declaration})
        for reference in data.get('references', []):
            targets = reference.get('targets', [])
            if ((deps is not None and file == deps)
                    or (rdeps is not None and any(link['file'] == rdeps for link in targets))
                    or (symbol is not None and (reference.get('member') == symbol
                        or any(link.get('symbol') == symbol for link in targets)))):
                references.append({'file': file, **reference})
    coverage = dict(index['coverage'])
    coverage['unresolved'] = sum(
        ref['resolution'] != 'STATIC_LOCAL_CANDIDATE'
        for data in files.values() for ref in data.get('references', [])
    )
    return {
        'schema_version': SCHEMA_VERSION, 'parser': index['parser'],
        'source_fingerprint': index['source_fingerprint'], 'query': {mode: value},
        'coverage': coverage, 'evidence': 'static_ast_only',
        'declarations': declarations[:limit], 'references': references[:limit],
        'total_declarations': len(declarations), 'total_references': len(references),
        'truncated': len(declarations) > limit or len(references) > limit,
    }


def bounded_result(result):
    payload = json.dumps(result, ensure_ascii=True, separators=(',', ':'))
    while len(payload) + 1 > MAX_QUERY_BYTES:
        matches = max((result['declarations'], result['references']), key=len)
        if not matches:
            raise ValueError('query metadata exceeds output budget')
        matches.pop()
        result['truncated'] = True
        payload = json.dumps(result, ensure_ascii=True, separators=(',', ':'))
    return payload


def write_index(index, output):
    output = Path(os.path.abspath(output))
    resolved = output.resolve()
    if resolved.is_relative_to(index['workspace']):
        raise ValueError('index output must be outside the source workspace')
    if output != resolved:
        raise ValueError('index output must have no symbolic link components')
    flags = os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW
    with os.fdopen(os.open(output, flags, 0o600), 'w', encoding='utf-8') as stream:
        json.dump(index, stream, ensure_ascii=True, indent=2)
        stream.write('\n')


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest='command', required=True)
    build = commands.add_parser('build', help='scan and write a new index outside the workspace')
    build.add_argument('--root', type=Path, required=True)
    build.add_argument('--output', type=Path, required=True)
    query = commands.add_parser('query', help='verify freshness and query a trusted local index')
    query.add_argument('--index', type=Path, required=True)
    selector = query.add_mutually_exclusive_group(required=True)
    selector.add_argument('--symbol', help='symbol name or Class.method')
    selector.add_argument('--deps')
    selector.add_argument('--rdeps')
    query.add_argument('--limit', type=int, default=25, help='maximum matches per result section')
    args = cli.parse_args(argv)
    try:
        if args.command == 'build':
            index = build_index(args.root)
            write_index(index, args.output)
            print(json.dumps({'source_fingerprint': index['source_fingerprint'],
                              'coverage': index['coverage']}, ensure_ascii=True))
        else:
            if not 1 <= args.limit <= 200:
                raise ValueError('query limit must be between 1 and 200')
            index = load_current_index(args.index)
            result = query_index(index, symbol=args.symbol, deps=args.deps, rdeps=args.rdeps,
                                 limit=args.limit)
            print(bounded_result(result))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(f'codebase_index: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
