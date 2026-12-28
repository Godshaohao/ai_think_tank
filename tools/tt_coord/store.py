"""Local SQLite WAL coordination store (R2 read-only projection & stable identity).

Uses Python stdlib sqlite3 with the canonical schema in schema.sql (user_version=1).
Local filesystems ONLY; refuses NFS/network mounts and symlinks.
"""
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import uuid

from tt_build.project import digest, ident, require
from tt_build.state import local, private

SCHEMA_VERSION = 1
SCHEMA_PATH = Path(__file__).resolve().parent / 'schema.sql'
DB_FILENAME = 'coord.sqlite'
DEFAULT_BUSY_TIMEOUT_MS = 2000
MAX_PAGE_LIMIT = 100
DEFAULT_PAGE_LIMIT = 20


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def stable_id(value, label='identifier'):
    require(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value),
            f'invalid {label}')
    return value


def coord_home(raw=None):
    val = raw or os.environ.get('TT_COORD_HOME', str(Path.home() / '.tt-coord'))
    home = Path(val)
    require(home.is_absolute() and home == home.resolve(strict=False),
            'require canonical absolute TT_COORD_HOME')
    local(home)
    return home


def db_path(home):
    p = home / DB_FILENAME
    require(not p.is_symlink(), 'coord database must not be a symlink')
    return p


def connect(home, *, readonly=False, busy_timeout_ms=DEFAULT_BUSY_TIMEOUT_MS):
    private(home)
    p = db_path(home)
    if readonly:
        require(p.is_file(), 'coordination database not initialized')
        uri = f'file:{p}?mode=ro'
        con = sqlite3.connect(uri, uri=True, timeout=busy_timeout_ms / 1000.0, isolation_level=None)
    else:
        con = sqlite3.connect(str(p), timeout=busy_timeout_ms / 1000.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute(f'PRAGMA busy_timeout = {int(busy_timeout_ms)}')
    con.execute('PRAGMA foreign_keys = ON')
    return con


def write_tx(con, fn, *, retries=5):
    """Run fn(con) inside a short BEGIN IMMEDIATE transaction with bounded BUSY retry."""
    for attempt in range(retries + 1):
        try:
            con.execute('BEGIN IMMEDIATE')
            try:
                result = fn(con)
                con.execute('COMMIT')
                return result
            except BaseException:
                if con.in_transaction:
                    con.execute('ROLLBACK')
                raise
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            is_busy = getattr(exc, 'sqlite_errorcode', None) in (5, 6) or 'locked' in msg or 'busy' in msg
            if is_busy and attempt < retries:
                time.sleep(0.02 * (attempt + 1))
                continue
            raise


def init_db(home):
    os.umask(0o077)
    private(home)
    p = db_path(home)
    con = connect(home, readonly=False)
    try:
        mode = con.execute('PRAGMA journal_mode=WAL').fetchone()[0]
        require(mode.lower() == 'wal', f'expected WAL journal mode, got {mode}')
        cur_ver = con.execute('PRAGMA user_version').fetchone()[0]
        if cur_ver == 0:
            schema_sql = SCHEMA_PATH.read_text(encoding='utf-8')
            con.executescript(schema_sql)
            con.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
        else:
            require(cur_ver == SCHEMA_VERSION, f'unsupported coord schema user_version={cur_ver}')
        if p.exists():
            os.chmod(p, 0o600)
        return dict(
            status='READY',
            home=str(home),
            db=str(p),
            journal_mode=mode,
            schema_version=SCHEMA_VERSION,
            authority='projection_only',
        )
    finally:
        con.close()


def git_worktree_info(root):
    root_p = Path(root)
    require(root_p.is_absolute() and root_p == root_p.resolve(strict=True),
            'require canonical absolute worktree root')
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env['GIT_OPTIONAL_LOCKS'] = '0'
    env['LC_ALL'] = 'C'

    def rev(*args):
        out = subprocess.check_output(['git', '-C', str(root_p), *args], env=env, stderr=subprocess.PIPE, timeout=15)
        return out.decode('utf-8').strip()

    top = Path(rev('rev-parse', '--path-format=absolute', '--show-toplevel')).resolve()
    require(top == root_p, 'expected git worktree top-level root')
    common_dir = Path(rev('rev-parse', '--path-format=absolute', '--git-common-dir')).resolve()
    git_dir = Path(rev('rev-parse', '--path-format=absolute', '--git-dir')).resolve()
    try:
        head = rev('rev-parse', '--verify', 'HEAD')
    except subprocess.CalledProcessError:
        head = None
    try:
        branch = rev('branch', '--show-current') or None
    except subprocess.CalledProcessError:
        branch = None

    def key(p):
        st = p.stat()
        return digest([str(p), st.st_dev, st.st_ino])[:24]

    return dict(
        canonical_root=str(root_p),
        common_dir_key=key(common_dir),
        git_dir_key=key(git_dir),
        head_commit=head,
        branch=branch,
    )


def register_project(home, root, *, project_id=None, alias=None):
    info = git_worktree_info(root)
    pid = stable_id(project_id, 'project_id') if project_id else f'proj-{uuid.uuid4()}'
    if alias is not None:
        alias = ident(alias)
    now = utc_now()
    con = connect(home, readonly=False)
    try:
        def op(c):
            existing = c.execute('SELECT * FROM projects WHERE project_id=?', (pid,)).fetchone()
            if existing:
                require(existing['common_dir_key'] == info['common_dir_key'],
                        'project_id already bound to a different repository')
                row = dict(existing)
            else:
                c.execute(
                    'INSERT INTO projects(project_id, alias, common_dir_key, canonical_root, created_at) '
                    'VALUES (?, ?, ?, ?, ?)',
                    (pid, alias, info['common_dir_key'], info['canonical_root'], now),
                )
                row = dict(c.execute('SELECT * FROM projects WHERE project_id=?', (pid,)).fetchone())
            wt_id = f"wt-{info['git_dir_key'][:12]}"
            c.execute(
                'INSERT INTO worktrees(project_id, worktree_id, canonical_root, branch, head_commit, '
                'git_dir_key, status, observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(project_id, worktree_id) DO UPDATE SET '
                'branch=excluded.branch, head_commit=excluded.head_commit, observed_at=excluded.observed_at',
                (pid, wt_id, info['canonical_root'], info['branch'], info['head_commit'],
                 info['git_dir_key'], 'ACTIVE', now),
            )
            return dict(status='REGISTERED', project=row, worktree_id=wt_id)
        return write_tx(con, op)
    finally:
        con.close()


def register_worktree(home, project_id, root, *, worktree_id=None):
    pid = stable_id(project_id, 'project_id')
    info = git_worktree_info(root)
    wt_id = stable_id(worktree_id, 'worktree_id') if worktree_id else f"wt-{info['git_dir_key'][:12]}"
    now = utc_now()
    con = connect(home, readonly=False)
    try:
        def op(c):
            proj = c.execute('SELECT * FROM projects WHERE project_id=?', (pid,)).fetchone()
            require(proj is not None, 'unknown project_id')
            require(proj['common_dir_key'] == info['common_dir_key'],
                    'worktree does not share git-common-dir with project')
            c.execute(
                'INSERT INTO worktrees(project_id, worktree_id, canonical_root, branch, head_commit, '
                'git_dir_key, status, observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(project_id, worktree_id) DO UPDATE SET '
                'canonical_root=excluded.canonical_root, branch=excluded.branch, '
                'head_commit=excluded.head_commit, observed_at=excluded.observed_at',
                (pid, wt_id, info['canonical_root'], info['branch'], info['head_commit'],
                 info['git_dir_key'], 'ACTIVE', now),
            )
            return dict(status='REGISTERED', project_id=pid, worktree_id=wt_id,
                        canonical_root=info['canonical_root'], branch=info['branch'],
                        head_commit=info['head_commit'])
        return write_tx(con, op)
    finally:
        con.close()


def doctor(home):
    p = db_path(home)
    con = connect(home, readonly=True)
    try:
        schema_ver = con.execute('PRAGMA user_version').fetchone()[0]
        journal = con.execute('PRAGMA journal_mode').fetchone()[0]
        fk = con.execute('PRAGMA foreign_keys').fetchone()[0]
        integrity = con.execute('PRAGMA integrity_check').fetchone()[0]
        counts = {
            t: con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]
            for t in ('projects', 'worktrees', 'agents', 'sessions',
                      'task_projection', 'event_projection', 'import_cursors', 'build_receipt_refs')
        }
        stale_cursors = [
            dict(r) for r in con.execute(
                "SELECT project_id, source_name, status, error_count, partial_tail_bytes, updated_at "
                "FROM import_cursors WHERE status != 'OK' OR error_count > 0 OR partial_tail_bytes > 0"
            ).fetchall()
        ]
        return dict(
            status='OK' if integrity == 'ok' and schema_ver == SCHEMA_VERSION else 'DEGRADED',
            home=str(home),
            db=str(p),
            schema_version=schema_ver,
            journal_mode=journal,
            foreign_keys=bool(fk),
            integrity_check=integrity,
            counts=counts,
            stale_or_degraded_cursors=stale_cursors,
            authority='projection_only',
            claim_enabled=False,
        )
    finally:
        con.close()


def _clamp_limit(limit):
    lim = int(limit if limit is not None else DEFAULT_PAGE_LIMIT)
    require(1 <= lim <= MAX_PAGE_LIMIT, f'limit must be between 1 and {MAX_PAGE_LIMIT}')
    return lim


def project_status(home, project_id):
    pid = stable_id(project_id, 'project_id')
    con = connect(home, readonly=True)
    try:
        proj = con.execute('SELECT * FROM projects WHERE project_id=?', (pid,)).fetchone()
        require(proj is not None, 'unknown project_id')
        wts = [dict(r) for r in con.execute(
            'SELECT * FROM worktrees WHERE project_id=? ORDER BY worktree_id', (pid,)
        ).fetchall()]
        cursors = [dict(r) for r in con.execute(
            'SELECT * FROM import_cursors WHERE project_id=? ORDER BY source_name', (pid,)
        ).fetchall()]
        task_counts = {
            r['state']: r['cnt'] for r in con.execute(
                'SELECT state, COUNT(*) AS cnt FROM task_projection WHERE project_id=? GROUP BY state', (pid,)
            ).fetchall()
        }
        return dict(
            status='OK',
            project=dict(proj),
            worktrees=wts,
            task_counts=task_counts,
            cursors=cursors,
            projection=True,
            authority='legacy_read_only',
            claim_enabled=False,
        )
    finally:
        con.close()


def agent_list(home, project_id, *, limit=DEFAULT_PAGE_LIMIT):
    pid = stable_id(project_id, 'project_id')
    lim = _clamp_limit(limit)
    con = connect(home, readonly=True)
    try:
        rows = [dict(r) for r in con.execute(
            'SELECT * FROM agents WHERE project_id=? ORDER BY agent_instance_id LIMIT ?',
            (pid, lim),
        ).fetchall()]
        sessions = [dict(r) for r in con.execute(
            'SELECT * FROM sessions WHERE project_id=? ORDER BY observed_at DESC, session_id LIMIT ?',
            (pid, lim),
        ).fetchall()]
        return dict(status='OK', project_id=pid, agents=rows, sessions=sessions,
                    projection=True, claim_enabled=False)
    finally:
        con.close()


def task_list(home, project_id, *, state=None, limit=DEFAULT_PAGE_LIMIT, offset=0):
    pid = stable_id(project_id, 'project_id')
    lim = _clamp_limit(limit)
    off = max(0, int(offset))
    con = connect(home, readonly=True)
    try:
        if state:
            rows = [dict(r) for r in con.execute(
                'SELECT * FROM task_projection WHERE project_id=? AND state=? '
                'ORDER BY task_id, source_name LIMIT ? OFFSET ?',
                (pid, state, lim, off),
            ).fetchall()]
        else:
            rows = [dict(r) for r in con.execute(
                'SELECT * FROM task_projection WHERE project_id=? '
                'ORDER BY task_id, source_name LIMIT ? OFFSET ?',
                (pid, lim, off),
            ).fetchall()]
        return dict(status='OK', project_id=pid, tasks=rows, limit=lim, offset=off,
                    projection=True, authority='legacy_read_only', claim_enabled=False)
    finally:
        con.close()


def task_show(home, project_id, task_id):
    pid = stable_id(project_id, 'project_id')
    tid = stable_id(task_id, 'task_id')
    con = connect(home, readonly=True)
    try:
        rows = [dict(r) for r in con.execute(
            'SELECT * FROM task_projection WHERE project_id=? AND task_id=? ORDER BY source_name',
            (pid, tid),
        ).fetchall()]
        builds = [dict(r) for r in con.execute(
            'SELECT * FROM build_receipt_refs WHERE project_id=? AND task_id=? ORDER BY observed_at DESC LIMIT 20',
            (pid, tid),
        ).fetchall()]
        return dict(
            status='OK' if rows or builds else 'NOT_FOUND',
            project_id=pid,
            task_id=tid,
            projections=rows,
            build_receipts=builds,
            projection=True,
            authority='legacy_read_only',
            claim_enabled=False,
        )
    finally:
        con.close()


def events_query(home, project_id, *, after_seq=0, task_id=None, limit=DEFAULT_PAGE_LIMIT):
    pid = stable_id(project_id, 'project_id')
    lim = _clamp_limit(limit)
    after = max(0, int(after_seq))
    con = connect(home, readonly=True)
    try:
        if task_id:
            tid = stable_id(task_id, 'task_id')
            rows = [dict(r) for r in con.execute(
                'SELECT * FROM event_projection WHERE project_id=? AND task_id=? AND seq>? '
                'ORDER BY seq LIMIT ?',
                (pid, tid, after, lim),
            ).fetchall()]
        else:
            rows = [dict(r) for r in con.execute(
                'SELECT * FROM event_projection WHERE project_id=? AND seq>? '
                'ORDER BY seq LIMIT ?',
                (pid, after, lim),
            ).fetchall()]
        next_cursor = rows[-1]['seq'] if rows else after
        return dict(status='OK', project_id=pid, events=rows, next_cursor=next_cursor,
                    limit=lim, projection=True)
    finally:
        con.close()


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()
