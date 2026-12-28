"""Validate trusted operator registrations and calculate exact build inputs."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tomllib


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def ident(value):
    require(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}', value), 'invalid identifier')
    return value


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def checksum(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


MAX_MANIFEST_ENTRIES = 256
MAX_GLOB_MATCHES_CAP = 1024
DEFAULT_GLOB_MAX_MATCHES = 256


def _safe_rel_pattern(value):
    require(isinstance(value, str) and value and '\0' not in value, 'invalid input path')
    p = Path(value)
    require(not p.is_absolute() and '..' not in p.parts, 'input path must be relative without ..')
    return value


def _check_under_root(candidate, base_root):
    resolved = candidate.resolve(strict=False)
    require(resolved.is_relative_to(base_root), 'input path escapes authorized root')
    return resolved


def load_inputs_manifest(manifest_path, root, project):
    """Validate an operator-supplied declarative build_inputs manifest.

    Covers only explicitly declared files, bounded globs, and artifact_ref digests.
    Never scans unrelated directories or copies large external artifacts.
    """
    mpath = Path(manifest_path)
    require(mpath.is_absolute() and mpath == mpath.resolve(strict=True),
            'require canonical absolute inputs manifest path')
    require(mpath.is_file() and not mpath.is_symlink(), 'inputs manifest must be a regular file')
    raw_bytes = mpath.read_bytes()
    manifest_sha = hashlib.sha256(raw_bytes).hexdigest()
    data = json.loads(raw_bytes.decode('utf-8'))
    require(isinstance(data, dict) and data.get('schema_version') == 1,
            'unsupported build_inputs manifest schema')
    require(data.get('project_id') == project, 'build_inputs manifest project_id mismatch')
    allowed_ext_raw = data.get('allowed_external_roots', [])
    require(isinstance(allowed_ext_raw, list), 'allowed_external_roots must be a list')
    allowed_ext = []
    for ext in allowed_ext_raw:
        require(isinstance(ext, str) and ext and '\0' not in ext, 'invalid external root')
        ep = Path(ext)
        require(ep.is_absolute() and ep == ep.resolve(strict=True) and ep.is_dir(),
                'allowed_external_root must be an existing canonical absolute directory')
        allowed_ext.append(ep)
    entries = data.get('inputs')
    require(isinstance(entries, list) and len(entries) <= MAX_MANIFEST_ENTRIES,
            'build_inputs manifest inputs must be a bounded list')
    root_resolved = Path(root).resolve(strict=True)
    digest_items = []
    missing_required = []
    for idx, item in enumerate(entries):
        require(isinstance(item, dict), f'invalid input entry at {idx}')
        kind = item.get('kind')
        required = bool(item.get('required', True))
        if kind == 'artifact_ref':
            aid = item.get('id')
            asha = item.get('sha256')
            require(isinstance(aid, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', aid),
                    'invalid artifact_ref id')
            require(isinstance(asha, str) and re.fullmatch(r'[0-9a-f]{64}', asha),
                    'artifact_ref sha256 must be 64 lowercase hex chars')
            digest_items.append({'kind': kind, 'id': aid, 'sha256': asha, 'required': required})
            continue
        require(kind in ('file', 'glob'), f'unsupported input kind: {kind}')
        rel = _safe_rel_pattern(item.get('path'))
        ext_root_raw = item.get('external_root')
        if ext_root_raw is not None:
            require(isinstance(ext_root_raw, str), 'invalid external_root')
            base_root = Path(ext_root_raw)
            require(base_root in allowed_ext, 'external_root not in allowed_external_roots')
        else:
            base_root = root_resolved
        if kind == 'file':
            target = base_root / rel
            if target.is_symlink():
                resolved = _check_under_root(target, base_root)
                require(resolved.is_file(), 'symlinked declared input is not a regular file')
                file_sha = checksum(resolved)
                digest_items.append({'kind': kind, 'base': str(base_root), 'path': rel,
                                     'symlink_to': str(resolved.relative_to(base_root)),
                                     'sha256': file_sha, 'required': required})
            elif not target.exists():
                if required:
                    missing_required.append(f'{rel}')
                digest_items.append({'kind': kind, 'base': str(base_root), 'path': rel, 'sha256': None,
                                     'required': required})
            else:
                resolved = _check_under_root(target, base_root)
                require(resolved.is_file(), f'declared input is not a regular file: {rel}')
                digest_items.append({'kind': kind, 'base': str(base_root), 'path': rel,
                                     'sha256': checksum(resolved), 'required': required})
        else:
            max_matches = int(item.get('max_matches', DEFAULT_GLOB_MAX_MATCHES))
            require(1 <= max_matches <= MAX_GLOB_MATCHES_CAP, 'invalid glob max_matches')
            file_matches = []
            # Stream glob results and abort immediately past max_matches instead of materializing all paths.
            for m in base_root.glob(rel):
                resolved = _check_under_root(m, base_root)
                if resolved.is_file():
                    file_matches.append((str(m.relative_to(base_root)), resolved))
                    require(len(file_matches) <= max_matches, f'glob exceeds max_matches: {rel}')
            if not file_matches and required:
                missing_required.append(f'{rel}')
            file_matches.sort(key=lambda pair: pair[0])
            digest_items.append({
                'kind': kind,
                'base': str(base_root),
                'path': rel,
                'required': required,
                'matches': {name: checksum(resolved) for name, resolved in file_matches},
            })
    return {
        'inputs_manifest': str(mpath),
        'inputs_manifest_sha256': manifest_sha,
        'declared_inputs_status': 'MISSING_REQUIRED' if missing_required else 'DECLARED',
        'declared_inputs_sha256': digest(digest_items),
        'declared_inputs_missing': sorted(missing_required),
        'declared_inputs_count': len(digest_items),
    }


class MetadataError(ValueError):
    def __init__(self, detail):
        self.detail = detail
        super().__init__('cargo metadata failed; check offline dependencies, config and Cargo.lock')


def command(root, args, env=None):
    if env is None:
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        env['GIT_OPTIONAL_LOCKS'] = '0'
    result = subprocess.run(args, cwd=root, env=env, capture_output=True, timeout=30)
    if result.returncode and args[1] == 'metadata':
        raise MetadataError(result.stderr[-65536:].decode(errors='replace'))
    require(result.returncode == 0, f'{Path(args[0]).name} {args[1]} failed ({result.returncode})')
    return result.stdout


def repository(root):
    root = Path(root)
    require(root.is_absolute() and root == root.resolve(strict=True), 'use the canonical absolute project root')
    def path(flag):
        return Path(command(root, ['git', 'rev-parse', '--path-format=absolute', flag]).decode().rstrip()).resolve()
    require(path('--show-toplevel') == root, 'expected git root')
    for name in ('Cargo.toml', 'Cargo.lock'):
        p = root / name
        require(p.is_file() and not p.is_symlink(), f'expected regular {name}')
    def key(p):
        s = p.stat()
        return digest([str(p), s.st_dev, s.st_ino])[:24]
    return dict(root=str(root), common=key(path('--git-common-dir')),
                worktree=key(path('--git-dir')), source=key(root))


def source(root):
    commit = command(root, ['git', 'rev-parse', '--verify', 'HEAD']).decode().strip()
    # NUL-safe, no writes to the user's index. Include ordinary untracked files.
    files = command(root, ['git', 'ls-files', '-z', '--others', '--exclude-standard'])
    extra = {}
    for name in files.split(b'\0'):
        if not name:
            continue
        p = root / os.fsdecode(name)
        require(p.is_file() or p.is_symlink(), 'unsupported untracked input')
        extra[name.hex()] = [p.lstat().st_mode, os.readlink(p) if p.is_symlink() else checksum(p)]
    diff = command(root, ['git', 'diff', '--binary', '--no-ext-diff', '--no-textconv', 'HEAD', '--'])
    return dict(commit=commit, dirty=digest([hashlib.sha256(diff).hexdigest(), extra]) if diff or extra else 'clean',
                lock_sha256=checksum(root / 'Cargo.lock'))


def parse_cargo(args):
    require(len(args) >= 3 and args[0] == 'cargo' and args[1] in ('check', 'build', 'test'),
            'expected cargo check/build/test --locked')
    flags, values = set(), {}
    it = iter(args[2:])
    for opt in it:
        require(opt not in flags and opt not in values, 'duplicate flag')
        if opt in ('--locked', '--offline', '--workspace', '--release', '--no-default-features', '--lib'):
            flags.add(opt)
        else:
            require(opt in ('-p', '--features', '--target'), 'unsupported Cargo option')
            value = next(it, '')
            pattern = r'[A-Za-z0-9_][A-Za-z0-9_-]*'
            if opt == '--features':
                pattern += r'(?:[,/][A-Za-z0-9_][A-Za-z0-9_-]*)*'
            require(len(value) <= 512 and re.fullmatch(pattern, value), 'invalid Cargo argument')
            values[opt] = value
    require('--locked' in flags and not ('--workspace' in flags and '-p' in values),
            'require --locked and at most one workspace/package selector')
    return dict(profile='release' if '--release' in flags else 'dev',
                features=values.get('--features', ''), no_defaults='--no-default-features' in flags,
                target=values.get('--target'))


def environment(root):
    keys = ('PATH', 'HOME', 'USER', 'LANG', 'LC_ALL', 'RUSTUP_HOME', 'RUSTUP_TOOLCHAIN',
            'CARGO_HOME', 'RUSTFLAGS', 'CARGO_ENCODED_RUSTFLAGS', 'RUSTDOCFLAGS',
            'CC', 'CXX', 'AR', 'CFLAGS', 'CXXFLAGS', 'LDFLAGS', 'PKG_CONFIG_PATH')
    env = {k: os.environ[k] for k in keys if k in os.environ}
    env.update(CARGO_NET_OFFLINE='true', RUSTUP_AUTO_INSTALL='0', CARGO_TERM_COLOR='never',
               TT_BUILD_ACTIVE='1', RUST_TEST_THREADS='1')
    configs = {}
    dirs = [d / '.cargo' for d in (root, *root.parents)]
    dirs.append(Path(env.get('CARGO_HOME', Path.home() / '.cargo')))
    for d in dirs:
        require(d.is_absolute(), 'use absolute Cargo Home')
        for name in ('config', 'config.toml'):
            p = d / name
            if not p.exists():
                continue
            config = tomllib.loads(p.read_text())
            require('include' not in config, 'review included Cargo configs before use')
            require(not any(k in config.get('env', {}) for k in
                            ('CARGO_TARGET_DIR', 'CARGO_BUILD_BUILD_DIR', 'CARGO_BUILD_TARGET_DIR')),
                    'ambiguous Cargo output override')
            configs[str(p)] = checksum(p)
    return env, configs


def installed(name, root, env):
    path = shutil.which(name, path=env['PATH'])
    require(path and Path(path).is_absolute(), f'preinstall {name} offline')
    rustup = shutil.which('rustup', path=env['PATH'])
    if rustup and os.path.samefile(path, rustup):
        path = command(root, [rustup, 'which', name], env).decode().strip()
    require(Path(path).is_absolute() and os.access(path, os.X_OK), f'invalid {name} path')
    return path


def plan(home, task, binding, args):
    opts = parse_cargo(args)
    root = Path(binding['root'])
    env, configs = environment(root)
    require(digest([env, configs]) == binding['trusted_env'], 'build environment or config changed since registration')
    actual = repository(root)
    require(all(binding[k] == v for k, v in actual.items()), 'registered worktree changed')
    cargo = installed('cargo', root, env)
    env['RUSTC'] = installed('rustc', root, env)
    versions = {k: command(root, [v, '-Vv'], env).decode().strip()
                for k, v in [('cargo', cargo), ('rustc', env['RUSTC'])]}
    require(versions['cargo'].startswith('cargo ') and versions['rustc'].startswith('rustc '),
            'unrecognized toolchain')
    if not opts['target']:
        opts['target'] = next((line[6:] for line in versions['rustc'].splitlines()
                               if line.startswith('host: ')), 'unknown')
        for p in configs:
            target = tomllib.loads(Path(p).read_text()).get('build', {}).get('target')
            if target:
                opts['target'] = target
                break
    fingerprint = digest([env, cargo, configs])
    profile = digest([versions, fingerprint, opts])[:24]
    identity = source(root)
    manifest_path = binding.get('inputs_manifest')
    if manifest_path:
        declared = load_inputs_manifest(manifest_path, root, binding['project'])
    else:
        declared = {
            'inputs_manifest': None,
            'inputs_manifest_sha256': None,
            'declared_inputs_status': 'UNDECLARED',
            'declared_inputs_sha256': None,
            'declared_inputs_missing': [],
            'declared_inputs_count': 0,
        }
    project = binding['project']
    if binding['candidate']:
        require(identity['commit'] == binding['candidate'] and identity['dirty'] == 'clean',
                'integration requires exact clean candidate')
        key = Path(project, 'integration', binding['candidate'], profile)
    else:
        key = Path(project, actual['worktree'], task, profile)
    slot = home / 'slots' / key
    env.update(CARGO_TARGET_DIR=str(slot / 'target'), CARGO_BUILD_TARGET_DIR=str(slot / 'target'),
               CARGO_BUILD_BUILD_DIR=str(slot / 'build'))
    record = dict(task=task, project=project, worktree=actual['worktree'], slot=str(key),
                  toolchain=versions, environment_sha256=fingerprint, config_sha256=configs,
                  target_dir=env['CARGO_TARGET_DIR'], build_dir=env['CARGO_BUILD_BUILD_DIR'],
                  **opts, **identity, **declared)
    return record, root, env, cargo


def verify_dirs(root, env, cargo, record):
    # Older Cargo keeps all intermediates under target. Do not assume an
    # independent build directory works just because the variable is set.
    meta = json.loads(command(root, [cargo, 'metadata', '--no-deps', '--format-version', '1',
                                     '--locked', '--offline'], env))
    require(Path(meta['workspace_root']) == root, 'workspace root mismatch')
    require(meta['target_directory'] == record['target_dir'], 'Cargo target isolation failed')
    actual = meta.get('build_directory')
    if actual is None:
        for p in record['config_sha256']:
            cfg = tomllib.loads(Path(p).read_text())
            require('build-dir' not in cfg.get('build', {}), 'cannot verify configured build-dir')
        record['build_dir_verified'] = False
    else:
        require(actual in (record['build_dir'], record['target_dir']), 'Cargo build isolation failed')
        record.update(build_dir=actual, build_dir_verified=True)
