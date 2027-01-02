"""Local SQLite WAL coordination store (R2.1 schema v2: trusted sources, stable identity, projections).

Uses Python stdlib sqlite3 with the canonical schema in schema.sql (user_version=2).
Local filesystems ONLY; refuses NFS/network mounts and symlinks.
"""
import datetime
import errno
import hashlib
import json
import os
from pathlib import Path
import random
import re
import sqlite3
import stat
import subprocess
import time
import uuid

from tt_build.project import digest, ident, require
from tt_build.state import local, private

SCHEMA_VERSION = 7
SCHEMA_PATH = Path(__file__).resolve().parent / 'schema.sql'
DB_FILENAME = 'coord.sqlite'
DEFAULT_BUSY_TIMEOUT_MS = 5000
DEFAULT_TX_DEADLINE_MS = 10000
MAX_PAGE_LIMIT = 100
DEFAULT_PAGE_LIMIT = 20
VALID_SOURCE_KINDS = ('events', 'task_guard', 'dispatch_state', 'build_receipt_root', 'review_records')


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


def write_tx(con, fn, *, deadline_ms=DEFAULT_TX_DEADLINE_MS, stats=None):
    """Run fn(con) inside a short BEGIN IMMEDIATE transaction with deadline-based BUSY backoff."""
    start = time.monotonic()
    deadline = start + (deadline_ms / 1000.0)
    backoff = 0.01
    attempt = 0
    while True:
        try:
            con.execute('BEGIN IMMEDIATE')
            try:
                result = fn(con)
                con.execute('COMMIT')
                if stats is not None:
                    stats['busy_retries'] = stats.get('busy_retries', 0) + attempt
                    stats['tx_ms'] = stats.get('tx_ms', 0.0) + ((time.monotonic() - start) * 1000.0)
                return result
            except BaseException:
                if con.in_transaction:
                    con.execute('ROLLBACK')
                raise
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            is_busy = getattr(exc, 'sqlite_errorcode', None) in (5, 6) or 'locked' in msg or 'busy' in msg
            now = time.monotonic()
            if is_busy and now < deadline:
                attempt += 1
                remaining = max(0.001, deadline - now)
                sleep_s = min(remaining, backoff + random.uniform(0.0, backoff * 0.5))
                time.sleep(sleep_s)
                backoff = min(0.2, backoff * 1.8)
                continue
            if stats is not None:
                stats['busy_retries'] = stats.get('busy_retries', 0) + attempt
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
        elif cur_ver in (1, 2, 3):
            return dict(
                status='MIGRATION_REQUIRED',
                home=str(home),
                db=str(p),
                current_schema_version=cur_ver,
                target_schema_version=SCHEMA_VERSION,
                error=f'schema v{cur_ver} detected; run `tt coord migrate` after stopping importers (never silently rewritten)',
            )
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
            claim_enabled=False,
        )
    finally:
        con.close()


def _require_schema_v2(con):
    ver = con.execute('PRAGMA user_version').fetchone()[0]
    require(ver == SCHEMA_VERSION,
            f'incompatible coord schema user_version={ver} (expected {SCHEMA_VERSION}); run `tt coord migrate` if older')
    return ver


DEFAULT_STALE_AFTER_SECONDS = 90
VALID_AGENT_MODES = ('execution', 'monitor', 'coordination')
_ANSI_OSC_RE = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-Z\\-_]')
_CTRL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]')
_SECRET_RE = re.compile(
    r'(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{16,}|Bearer\s+[A-Za-z0-9._-]{12,}|'
    r'(?:api[_-]?key|token|secret|password)\s*[=:]\s*[^\s,;"\']{6,})',
    re.I,
)


def sanitize_untrusted_text(text, max_len=512):
    """Strip ANSI/OSC escapes and control chars, redact secret patterns, and bound length (B2)."""
    if text is None:
        return ''
    s = str(text)
    s = _ANSI_OSC_RE.sub('', s)
    s = _CTRL_RE.sub('', s)
    s = _SECRET_RE.sub('[REDACTED]', s)
    if len(s) > max_len:
        return s[:max(0, max_len - 12)] + ' [truncated]'
    return s


def _parse_utc(ts):
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        dt = datetime.datetime.fromisoformat(ts.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except ValueError:
        return None


def normalize_agent_status(raw_status, *, heartbeat_at=None, last_seen=None,
                           now_iso=None, stale_after_seconds=DEFAULT_STALE_AFTER_SECONDS):
    """Normalize host status + heartbeat age into display status without conflating IDLE/STALE/DONE (B3)."""
    raw = str(raw_status or 'UNKNOWN').strip().upper()
    now_dt = _parse_utc(now_iso) if now_iso else datetime.datetime.now(datetime.timezone.utc)
    ts_dt = _parse_utc(heartbeat_at) or _parse_utc(last_seen)
    age = max(0, int((now_dt - ts_dt).total_seconds())) if (now_dt and ts_dt) else None
    stale_thresh = max(1, int(stale_after_seconds))

    mapping = {
        'ACTIVE': 'RUNNING',
        'RUNNING': 'RUNNING',
        'WORKING': 'RUNNING',
        'VERIFYING': 'RUNNING',
        'REVIEWING': 'RUNNING',
        'WAITING_TOOL': 'WAITING_TOOL',
        'WAITING_USER': 'WAITING_USER',
        'WAIT_USER': 'WAITING_USER',
        'WAIT_HUMAN': 'WAIT_HUMAN',
        'USER_REVIEW': 'WAITING_USER',
        'IDLE': 'IDLE',
        'REGISTERED': 'IDLE',
        'COMPLETED': 'COMPLETED',
        'SUCCEEDED': 'COMPLETED',
        'EXITED': 'EXITED',
        'ERROR': 'ERROR',
        'FAILED': 'ERROR',
        'BLOCKED': 'BLOCKED',
        'STALE': 'STALE',
        'OFFLINE': 'UNKNOWN',
        'UNKNOWN': 'UNKNOWN',
    }
    norm = mapping.get(raw, 'UNKNOWN')
    is_stale = False
    if norm in ('RUNNING', 'WAITING_TOOL') and (age is None or age > stale_thresh):
        norm = 'STALE'
        is_stale = True
    elif norm == 'STALE':
        is_stale = True

    return dict(
        display_status=norm,
        raw_host_state=raw,
        heartbeat_age_seconds=age,
        stale=is_stale,
        stale_after_seconds=stale_thresh,
        takeover_allowed=False,  # Heartbeat staleness NEVER authorizes forced takeover!
    )


VALID_ROLE_STATUSES = ('PENDING', 'VERIFIED', 'CONFLICT')


def register_agent(home, project_id, agent_instance_id, role=None, *, alias=None,
                   host_instance_id=None, worktree_id=None, mode='execution',
                   model=None, read_only=None, status='ACTIVE',
                   role_revision=None, role_status=None, role_provenance=None,
                   source_namespace='default', member_id=None):
    """Register an agent instance (distinct from role and optional member) within a project (B1 / v1.6)."""
    pid = stable_id(project_id, 'project_id')
    aid = stable_id(agent_instance_id, 'agent_instance_id')
    # Missing/empty role MUST default to UNKNOWN, never 'chief' (B1).
    role_s = stable_id(role, 'role') if (isinstance(role, str) and role.strip()) else 'UNKNOWN'
    require(mode in VALID_AGENT_MODES, f'invalid agent mode: {mode}')
    alias_s = stable_id(alias, 'alias') if alias else None
    host_s = stable_id(host_instance_id, 'host_instance_id') if host_instance_id else None
    wt_s = stable_id(worktree_id, 'worktree_id') if worktree_id else None
    ns_s = stable_id(source_namespace, 'source_namespace') if source_namespace else 'default'
    mem_s = stable_id(member_id, 'member_id') if member_id else None
    model_s = sanitize_untrusted_text(model, 128) if model else None
    ro_flag = 1 if (mode == 'monitor' or bool(read_only)) else 0

    eff_role_status = str(role_status).upper() if role_status else ('PENDING' if role_s == 'UNKNOWN' else 'VERIFIED')
    require(eff_role_status in VALID_ROLE_STATUSES, f'invalid role_status: {eff_role_status}')
    eff_role_rev = int(role_revision) if role_revision is not None else (0 if role_s == 'UNKNOWN' else 1)
    require(eff_role_rev >= 0, 'role_revision must be >= 0')
    prov_json = json.dumps(role_provenance if isinstance(role_provenance, dict) else {}, ensure_ascii=False, sort_keys=True)
    now = utc_now()
    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            require(c.execute('SELECT 1 FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                    'unknown project_id')
            if mem_s is not None:
                m_row = c.execute(
                    "SELECT member_id, status FROM members WHERE project_id=? AND member_id=?",
                    (pid, mem_s),
                ).fetchone()
                require(m_row is not None and m_row['status'] == 'ACTIVE',
                        f'UNAUTHORIZED_MEMBER_BINDING: unknown or inactive member_id={mem_s!r}')
            existing_ag = c.execute(
                'SELECT host_instance_id, status, heartbeat_at, last_seen, role, role_revision, '
                'role_status, activation_epoch, source_namespace, member_id '
                'FROM agents WHERE project_id=? AND agent_instance_id=?',
                (pid, aid),
            ).fetchone()
            next_act_epoch = 1
            if existing_ag is not None:
                ex_ns = existing_ag['source_namespace'] or 'default'
                require(ex_ns == ns_s,
                        f"SOURCE_NAMESPACE_CONFLICT: session {aid!r} belongs to namespace {ex_ns!r}, incoming {ns_s!r}")
                ex_norm = normalize_agent_status(
                    existing_ag['status'], heartbeat_at=existing_ag['heartbeat_at'],
                    last_seen=existing_ag['last_seen'],
                )
                if host_s and existing_ag['host_instance_id'] and existing_ag['host_instance_id'] != host_s:
                    if ex_norm['display_status'] not in ('EXITED', 'STALE', 'COMPLETED', 'UNKNOWN'):
                        raise ValueError(
                            f"HOST_INSTANCE_CONFLICT: agent_instance_id={aid} is active on host "
                            f"{existing_ag['host_instance_id']!r} (incoming host={host_s!r})"
                        )
                # Legitimate reconnect from EXITED/STALE/COMPLETED bumps activation_epoch monotonically.
                cur_ep = int(existing_ag['activation_epoch'] or 1)
                reconnecting = ex_norm['display_status'] in ('EXITED', 'STALE', 'COMPLETED')
                if reconnecting:
                    next_act_epoch = cur_ep + 1
                else:
                    next_act_epoch = cur_ep
                # Monotonic role_revision:
                # - On a LIVE active session, lower incoming revision is rejected (STALE_ROLE_REVISION).
                # - On a legitimate process restart reconnect (EXITED/STALE/COMPLETED), adopt SQLite watermark
                #   (same role keeps cur_rev; role switch advances to cur_rev + 1) so restart never deadlocks!
                # - CONFLICT status is always accepted at cur_rev to persist conflict evidence to SQLite.
                cur_rev = int(existing_ag['role_revision'] or 0)
                if eff_role_status == 'CONFLICT':
                    eff_role_rev_use = max(cur_rev, eff_role_rev)
                elif reconnecting:
                    if role_s != 'UNKNOWN' and existing_ag['role'] != 'UNKNOWN' and role_s != existing_ag['role']:
                        eff_role_rev_use = max(cur_rev + 1, eff_role_rev)
                    elif role_s != 'UNKNOWN':
                        eff_role_rev_use = max(cur_rev, eff_role_rev)
                    else:
                        eff_role_rev_use = cur_rev
                else:
                    if role_s != 'UNKNOWN' and eff_role_rev < cur_rev:
                        raise ValueError(
                            f"STALE_ROLE_REVISION: incoming role_revision={eff_role_rev} < current={cur_rev} for {aid}"
                        )
                    if role_s != 'UNKNOWN' and existing_ag['role'] != 'UNKNOWN' and role_s != existing_ag['role'] and eff_role_rev <= cur_rev:
                        eff_role_rev_use = cur_rev + 1
                    else:
                        eff_role_rev_use = max(cur_rev, eff_role_rev) if role_s != 'UNKNOWN' else cur_rev
            else:
                eff_role_rev_use = eff_role_rev

            c.execute(
                'INSERT INTO agents(project_id, agent_instance_id, alias, role, role_revision, role_status, '
                'role_provenance_json, mode, model, worktree_id, host_instance_id, activation_epoch, '
                'member_id, source_namespace, status, read_only, heartbeat_at, last_seen, source_id, source) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?) '
                'ON CONFLICT(project_id, agent_instance_id) DO UPDATE SET '
                'alias=COALESCE(excluded.alias, agents.alias), '
                "role=CASE WHEN excluded.role='UNKNOWN' AND agents.role!='UNKNOWN' THEN agents.role ELSE excluded.role END, "
                "role_revision=CASE WHEN excluded.role='UNKNOWN' AND agents.role!='UNKNOWN' THEN agents.role_revision ELSE MAX(agents.role_revision, excluded.role_revision) END, "
                "role_status=CASE WHEN excluded.role_status='CONFLICT' THEN 'CONFLICT' "
                "WHEN excluded.role='UNKNOWN' AND agents.role!='UNKNOWN' THEN agents.role_status ELSE excluded.role_status END, "
                "role_provenance_json=CASE WHEN excluded.role_status='CONFLICT' THEN excluded.role_provenance_json "
                "WHEN excluded.role='UNKNOWN' AND agents.role!='UNKNOWN' THEN agents.role_provenance_json ELSE excluded.role_provenance_json END, "
                'mode=excluded.mode, model=COALESCE(excluded.model, agents.model), '
                'worktree_id=COALESCE(excluded.worktree_id, agents.worktree_id), '
                'host_instance_id=COALESCE(excluded.host_instance_id, agents.host_instance_id), '
                'activation_epoch=excluded.activation_epoch, '
                'member_id=COALESCE(excluded.member_id, agents.member_id), '
                'status=excluded.status, read_only=excluded.read_only, '
                'heartbeat_at=excluded.heartbeat_at, last_seen=excluded.last_seen',
                (pid, aid, alias_s, role_s, eff_role_rev_use, eff_role_status, prov_json,
                 mode, model_s, wt_s, host_s, next_act_epoch, mem_s, ns_s, status, ro_flag, now, now, 'operator_registered'),
            )
            if mem_s is not None:
                c.execute(
                    'INSERT INTO member_bindings(project_id, member_id, agent_instance_id, bound_role, status, bound_by, bound_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?) '
                    'ON CONFLICT(project_id, member_id, agent_instance_id) DO UPDATE SET '
                    'bound_role=excluded.bound_role, status=excluded.status, bound_at=excluded.bound_at',
                    (pid, mem_s, aid, role_s, 'ACTIVE', 'operator', now),
                )
            row = dict(c.execute(
                'SELECT * FROM agents WHERE project_id=? AND agent_instance_id=?', (pid, aid)
            ).fetchone())
            return dict(status='REGISTERED', agent=row, schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def create_member(home, project_id, display_alias, *, member_id=None, created_by='operator'):
    """Create an explicit, system-assigned stable Member seat (duplicate display aliases get distinct member_ids, ID-08)."""
    pid = stable_id(project_id, 'project_id')
    alias_s = sanitize_untrusted_text(display_alias, 64)
    require(bool(alias_s), 'display_alias must be non-empty')
    mid = stable_id(member_id, 'member_id') if member_id else f"mem-{uuid.uuid4().hex[:12]}"
    now = utc_now()
    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            require(c.execute('SELECT 1 FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                    'unknown project_id')
            ex = c.execute('SELECT * FROM members WHERE project_id=? AND member_id=?', (pid, mid)).fetchone()
            if ex is not None:
                return dict(status='ALREADY_EXISTS', member=dict(ex), schema_version=SCHEMA_VERSION)
            c.execute(
                'INSERT INTO members(project_id, member_id, display_alias, status, created_by, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?)',
                (pid, mid, alias_s, 'ACTIVE', sanitize_untrusted_text(created_by, 64), now, now),
            )
            row = dict(c.execute('SELECT * FROM members WHERE project_id=? AND member_id=?', (pid, mid)).fetchone())
            return dict(status='CREATED', member=row, schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def bind_member_session(home, project_id, member_id, agent_instance_id, *, bound_role=None, bound_by='operator'):
    """Explicitly bind an existing session (`agent_instance_id`) to an active Member seat without merging roles/permissions (ID-08)."""
    pid = stable_id(project_id, 'project_id')
    mid = stable_id(member_id, 'member_id')
    aid = stable_id(agent_instance_id, 'agent_instance_id')
    role_s = stable_id(bound_role, 'bound_role') if bound_role else None
    now = utc_now()
    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            m = c.execute("SELECT * FROM members WHERE project_id=? AND member_id=? AND status='ACTIVE'", (pid, mid)).fetchone()
            require(m is not None, f'UNAUTHORIZED_MEMBER_BINDING: unknown or inactive member_id={mid!r}')
            ag = c.execute('SELECT * FROM agents WHERE project_id=? AND agent_instance_id=?', (pid, aid)).fetchone()
            require(ag is not None, f'unknown agent_instance_id={aid!r}')
            if ag['member_id'] and ag['member_id'] != mid:
                raise ValueError(f"MEMBER_REBIND_CONFLICT: session {aid!r} is already bound to member {ag['member_id']!r}")
            eff_role = role_s or ag['role'] or 'UNKNOWN'
            c.execute(
                'UPDATE agents SET member_id=? WHERE project_id=? AND agent_instance_id=?',
                (mid, pid, aid),
            )
            c.execute(
                'INSERT INTO member_bindings(project_id, member_id, agent_instance_id, bound_role, status, bound_by, bound_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(project_id, member_id, agent_instance_id) DO UPDATE SET '
                'bound_role=excluded.bound_role, status=excluded.status, bound_at=excluded.bound_at',
                (pid, mid, aid, eff_role, 'ACTIVE', sanitize_untrusted_text(bound_by, 64), now),
            )
            binding = dict(c.execute(
                'SELECT * FROM member_bindings WHERE project_id=? AND member_id=? AND agent_instance_id=?',
                (pid, mid, aid),
            ).fetchone())
            return dict(status='BOUND', binding=binding, schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def list_members(home, project_id):
    pid = stable_id(project_id, 'project_id')
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        mems = [dict(r) for r in con.execute(
            'SELECT * FROM members WHERE project_id=? ORDER BY created_at, member_id', (pid,)
        ).fetchall()]
        for m in mems:
            m['sessions'] = [dict(b) for b in con.execute(
                'SELECT b.agent_instance_id, b.bound_role, b.status AS binding_status, b.bound_at, '
                'a.role, a.role_revision, a.role_status, a.status AS session_status, a.worktree_id '
                'FROM member_bindings b LEFT JOIN agents a '
                'ON a.project_id=b.project_id AND a.agent_instance_id=b.agent_instance_id '
                'WHERE b.project_id=? AND b.member_id=? ORDER BY b.bound_at',
                (pid, m['member_id']),
            ).fetchall()]
        return dict(status='OK', project_id=pid, members=mems, schema_version=SCHEMA_VERSION)
    finally:
        con.close()


def agent_heartbeat(home, project_id, agent_instance_id, *, status=None,
                    host_instance_id=None, worktree_id=None, model=None, now_iso=None):
    """Record a lightweight programmatic survival heartbeat (never invokes LLM or grants DB write rights, B3)."""
    pid = stable_id(project_id, 'project_id')
    aid = stable_id(agent_instance_id, 'agent_instance_id')
    now = (_parse_utc(now_iso) or datetime.datetime.now(datetime.timezone.utc)).isoformat()
    host_s = stable_id(host_instance_id, 'host_instance_id') if host_instance_id else None
    wt_s = stable_id(worktree_id, 'worktree_id') if worktree_id else None
    model_s = sanitize_untrusted_text(model, 128) if model else None
    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            ex = c.execute(
                'SELECT * FROM agents WHERE project_id=? AND agent_instance_id=?', (pid, aid)
            ).fetchone()
            require(ex is not None, f'unknown agent_instance_id={aid} in project={pid}')
            # V15R-04: heartbeat MUST NEVER alter an already-bound host_instance_id, role, or mode!
            if ex['host_instance_id'] and host_s and ex['host_instance_id'] != host_s:
                raise ValueError(
                    f"HOST_INSTANCE_CONFLICT: heartbeat from host={host_s!r} cannot update "
                    f"agent={aid} bound to host={ex['host_instance_id']!r}"
                )
            eff_status = str(status).upper() if status else ex['status']
            c.execute(
                'UPDATE agents SET status=?, heartbeat_at=?, last_seen=?, '
                'host_instance_id=CASE WHEN host_instance_id IS NULL THEN ? ELSE host_instance_id END, '
                'worktree_id=COALESCE(?, worktree_id), model=COALESCE(?, model) '
                'WHERE project_id=? AND agent_instance_id=?',
                (eff_status, now, now, host_s, wt_s, model_s, pid, aid),
            )
            row = dict(c.execute(
                'SELECT * FROM agents WHERE project_id=? AND agent_instance_id=?', (pid, aid)
            ).fetchone())
            return dict(status='HEARTBEAT_RECORDED', project_id=pid, agent=row, schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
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
    """Register a Git project idempotently (P0R-06: repeat registration reuses logical project_id)."""
    info = git_worktree_info(root)
    requested_pid = stable_id(project_id, 'project_id') if project_id else None
    if alias is not None:
        alias = ident(alias)
    now = utc_now()
    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            by_common = c.execute(
                'SELECT * FROM projects WHERE common_dir_key=?', (info['common_dir_key'],)
            ).fetchone()
            if requested_pid:
                by_id = c.execute('SELECT * FROM projects WHERE project_id=?', (requested_pid,)).fetchone()
                if by_id:
                    require(by_id['common_dir_key'] == info['common_dir_key'],
                            'project_id already bound to a different repository')
                    row = dict(by_id)
                    status = 'ALREADY_REGISTERED'
                elif by_common:
                    raise ValueError(
                        f"repository already registered under project_id={by_common['project_id']}; "
                        f"cannot create duplicate project_id={requested_pid}"
                    )
                else:
                    c.execute(
                        'INSERT INTO projects(project_id, alias, common_dir_key, canonical_root, created_at) '
                        'VALUES (?, ?, ?, ?, ?)',
                        (requested_pid, alias, info['common_dir_key'], info['canonical_root'], now),
                    )
                    row = dict(c.execute('SELECT * FROM projects WHERE project_id=?', (requested_pid,)).fetchone())
                    status = 'REGISTERED'
            elif by_common:
                row = dict(by_common)
                status = 'ALREADY_REGISTERED'
            else:
                new_pid = f'proj-{uuid.uuid4()}'
                c.execute(
                    'INSERT INTO projects(project_id, alias, common_dir_key, canonical_root, created_at) '
                    'VALUES (?, ?, ?, ?, ?)',
                    (new_pid, alias, info['common_dir_key'], info['canonical_root'], now),
                )
                row = dict(c.execute('SELECT * FROM projects WHERE project_id=?', (new_pid,)).fetchone())
                status = 'REGISTERED'

            pid = row['project_id']
            existing_wt = c.execute(
                'SELECT * FROM worktrees WHERE project_id=? AND git_dir_key=?',
                (pid, info['git_dir_key']),
            ).fetchone()
            wt_id = existing_wt['worktree_id'] if existing_wt else f"wt-{info['git_dir_key'][:12]}"
            c.execute(
                'INSERT INTO worktrees(project_id, worktree_id, canonical_root, branch, head_commit, '
                'git_dir_key, status, observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(project_id, worktree_id) DO UPDATE SET '
                'branch=excluded.branch, head_commit=excluded.head_commit, observed_at=excluded.observed_at',
                (pid, wt_id, info['canonical_root'], info['branch'], info['head_commit'],
                 info['git_dir_key'], 'ACTIVE', now),
            )
            return dict(status=status, project=row, worktree_id=wt_id)
        return write_tx(con, op)
    finally:
        con.close()


def register_worktree(home, project_id, root, *, worktree_id=None):
    """Register a linked worktree without allowing explicit worktree_id rebinding (P0R-06)."""
    pid = stable_id(project_id, 'project_id')
    info = git_worktree_info(root)
    explicit_wt = stable_id(worktree_id, 'worktree_id') if worktree_id else None
    now = utc_now()
    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            proj = c.execute('SELECT * FROM projects WHERE project_id=?', (pid,)).fetchone()
            require(proj is not None, 'unknown project_id')
            require(proj['common_dir_key'] == info['common_dir_key'],
                    'worktree does not share git-common-dir with project')
            by_git = c.execute(
                'SELECT * FROM worktrees WHERE project_id=? AND git_dir_key=?',
                (pid, info['git_dir_key']),
            ).fetchone()
            if explicit_wt:
                by_id = c.execute(
                    'SELECT * FROM worktrees WHERE project_id=? AND worktree_id=?',
                    (pid, explicit_wt),
                ).fetchone()
                if by_id:
                    require(by_id['git_dir_key'] == info['git_dir_key']
                            and by_id['canonical_root'] == info['canonical_root'],
                            'worktree_id already bound to a different worktree')
                if by_git and by_git['worktree_id'] != explicit_wt:
                    raise ValueError(
                        f"worktree already registered under worktree_id={by_git['worktree_id']}; "
                        f"refusing to alias/rebind to {explicit_wt}"
                    )
                wt_id = explicit_wt
            elif by_git:
                wt_id = by_git['worktree_id']
            else:
                wt_id = f"wt-{info['git_dir_key'][:12]}"

            c.execute(
                'INSERT INTO worktrees(project_id, worktree_id, canonical_root, branch, head_commit, '
                'git_dir_key, status, observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(project_id, worktree_id) DO UPDATE SET '
                'branch=excluded.branch, head_commit=excluded.head_commit, observed_at=excluded.observed_at',
                (pid, wt_id, info['canonical_root'], info['branch'], info['head_commit'],
                 info['git_dir_key'], 'ACTIVE', now),
            )
            return dict(status='REGISTERED', project_id=pid, worktree_id=wt_id,
                        canonical_root=info['canonical_root'], git_dir_key=info['git_dir_key'],
                        branch=info['branch'], head_commit=info['head_commit'])
        return write_tx(con, op)
    finally:
        con.close()


def assert_no_symlink_components(base_root, target_path):
    """Verify no symlink exists at or between base_root and target_path."""
    base = Path(base_root)
    target = Path(target_path)
    require(base.is_absolute() and target.is_absolute(), 'paths must be absolute')
    try:
        rel = target.relative_to(base)
    except ValueError:
        raise ValueError(f'source path {target} escapes bound root {base}')
    cur = base
    require(not cur.is_symlink(), f'bound root must not be a symlink: {cur}')
    for part in rel.parts:
        cur = cur / part
        st = os.lstat(cur)
        require(not stat.S_ISLNK(st.st_mode), f'symlink component refused: {cur}')
    return target


def open_regular_nofollow(path):
    """Open an existing regular non-symlink file safely using O_NOFOLLOW and return (fd, fstat)."""
    p = Path(path)
    require(p.is_absolute(), f'expected absolute path: {p}')
    # Also ensure immediate parent components are not symlinks when checking resolved path.
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(str(p), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f'symlink refused: {p}') from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f'expected regular file: {p}')
        return fd, st
    except BaseException:
        os.close(fd)
        raise


def validate_runtime_source_path(wt_root, raw_p):
    """Validate source path is strictly inside either the bound worktree root OR private local TT_STATE_HOME."""
    wt_err = None
    try:
        assert_no_symlink_components(wt_root, raw_p)
        return
    except ValueError as exc:
        wt_err = exc
        if 'symlink' in str(exc).lower():
            raise
    state_home_env = os.environ.get('TT_STATE_HOME', '').strip()
    if state_home_env:
        sh = Path(state_home_env)
        if sh.is_absolute() and str(sh) == str(sh.resolve(strict=False)) and sh.is_dir() and not sh.is_symlink():
            try:
                private(sh)
                local(sh)
                assert_no_symlink_components(sh, raw_p)
                return
            except ValueError as exc:
                if 'symlink' in str(exc).lower():
                    raise
    raise wt_err or ValueError(f'source path {raw_p} escapes bound root {wt_root}')


def register_source(home, project_id, path, source_kind, *, worktree_id=None, source_id=None,
                    alias=None, host_instance_id=None, registered_by='operator'):
    """Register a trusted source bound to project_id (and worktree_id for workspace sources) (P0R-02/03)."""
    pid = stable_id(project_id, 'project_id')
    require(source_kind in VALID_SOURCE_KINDS, f'invalid source_kind: {source_kind}')
    raw_p = Path(path)
    require(raw_p.is_absolute(), 'source path must be absolute')
    # Reject explicit symlink leaf or parent traversal
    require('..' not in raw_p.parts, 'source path must not contain ..')
    if source_id is not None:
        source_id = stable_id(source_id, 'source_id')
    if alias is not None:
        alias = stable_id(alias, 'alias')
    if host_instance_id is not None:
        host_instance_id = stable_id(host_instance_id, 'host_instance_id')
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            proj = c.execute('SELECT * FROM projects WHERE project_id=?', (pid,)).fetchone()
            require(proj is not None, 'unknown project_id')

            if source_kind in ('build_receipt_root', 'review_records'):
                # Explicitly bound external root directory (must be real dir, no symlink).
                require(not raw_p.is_symlink(), f'symlink refused: {raw_p}')
                canon = raw_p.resolve(strict=True)
                require(str(canon) == str(raw_p), f'require canonical path (got {raw_p}, resolved {canon})')
                st = os.lstat(canon)
                require(stat.S_ISDIR(st.st_mode), f'expected directory for {source_kind}: {canon}')
                # Prevent claiming another project's root
                other_wt = c.execute(
                    'SELECT project_id FROM worktrees WHERE project_id!=? AND canonical_root=?',
                    (pid, str(canon)),
                ).fetchone()
                require(other_wt is None, 'external root matches another registered project worktree')
                bound_wt_id = None
                dev, ino = st.st_dev, st.st_ino
            else:
                require(worktree_id is not None, f'source_kind={source_kind} requires --worktree-id binding')
                bound_wt_id = stable_id(worktree_id, 'worktree_id')
                wt = c.execute(
                    'SELECT * FROM worktrees WHERE project_id=? AND worktree_id=?',
                    (pid, bound_wt_id),
                ).fetchone()
                require(wt is not None, 'unknown worktree_id for project')
                validate_runtime_source_path(wt['canonical_root'], raw_p)
                canon = raw_p.resolve(strict=True)
                validate_runtime_source_path(wt['canonical_root'], canon)
                require(str(canon) == str(raw_p), f'require canonical path (got {raw_p}, resolved {canon})')
                fd, st = open_regular_nofollow(canon)
                os.close(fd)
                dev, ino = st.st_dev, st.st_ino

            # Ensure this canonical path is NOT already registered to a DIFFERENT project!
            conflict = c.execute(
                'SELECT project_id, source_id FROM sources WHERE project_id!=? AND canonical_path=?',
                (pid, str(canon)),
            ).fetchone()
            if conflict is not None:
                raise ValueError(f"source path already bound to another project ({conflict['project_id']})")

            existing = c.execute(
                'SELECT * FROM sources WHERE project_id=? AND source_kind=? AND canonical_path=?',
                (pid, source_kind, str(canon)),
            ).fetchone()
            if existing:
                if source_id and existing['source_id'] != source_id:
                    raise ValueError(f"source already registered as {existing['source_id']}")
                if bound_wt_id and existing['worktree_id'] and existing['worktree_id'] != bound_wt_id:
                    raise ValueError('source already bound to a different worktree_id')
                c.execute(
                    'UPDATE sources SET alias=COALESCE(?, alias), host_instance_id=COALESCE(?, host_instance_id), '
                    'source_dev=?, source_inode=?, updated_at=? WHERE source_id=?',
                    (alias, host_instance_id, dev, ino, now, existing['source_id']),
                )
                row = dict(c.execute('SELECT * FROM sources WHERE source_id=?', (existing['source_id'],)).fetchone())
                return dict(status='ALREADY_REGISTERED', source=row)

            sid = source_id or f"src-{digest([pid, bound_wt_id or 'project', source_kind, str(canon)])[:16]}"
            by_sid = c.execute('SELECT * FROM sources WHERE source_id=?', (sid,)).fetchone()
            require(by_sid is None, f'source_id already bound to another source: {sid}')
            c.execute(
                'INSERT INTO sources(source_id, project_id, worktree_id, source_kind, alias, canonical_path, '
                'source_dev, source_inode, generation, host_instance_id, registered_by, status, notes, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, NULL, ?, ?)',
                (sid, pid, bound_wt_id, source_kind, alias or source_kind, str(canon),
                 dev, ino, host_instance_id, registered_by, 'ACTIVE', now, now),
            )
            row = dict(c.execute('SELECT * FROM sources WHERE source_id=?', (sid,)).fetchone())
            return dict(status='REGISTERED', source=row)
        return write_tx(con, op)
    finally:
        con.close()


def source_list(home, project_id):
    pid = stable_id(project_id, 'project_id')
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        rows = [dict(r) for r in con.execute(
            'SELECT * FROM sources WHERE project_id=? ORDER BY source_kind, source_id', (pid,)
        ).fetchall()]
        return dict(status='OK', project_id=pid, sources=rows, schema_version=SCHEMA_VERSION)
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
        if schema_ver != SCHEMA_VERSION:
            return dict(
                status='MIGRATION_REQUIRED' if schema_ver == 1 else 'DEGRADED',
                home=str(home),
                db=str(p),
                schema_version=schema_ver,
                expected_schema_version=SCHEMA_VERSION,
                journal_mode=journal,
                foreign_keys=bool(fk),
                integrity_check=integrity,
                authority='projection_only',
                claim_enabled=False,
            )
        counts = {
            t: con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]
            for t in ('projects', 'worktrees', 'sources', 'agents', 'sessions',
                      'task_projection', 'dispatch_attempts', 'event_projection',
                      'import_cursors', 'build_receipt_refs', 'coord_tasks',
                      'write_intents', 'decision_refs', 'review_requests',
                      'mailbox_messages', 'mailbox_recipients', 'objections',
                      'context_packs', 'eval_runs', 'experiments', 'experiment_candidates',
                      'decision_outbox', 'recovery_requests')
        }
        stale_cursors = [
            dict(r) for r in con.execute(
                "SELECT project_id, source_id, source_name, status, conflict_flag, error_count, "
                "partial_tail_bytes, updated_at FROM import_cursors "
                "WHERE status != 'OK' OR conflict_flag != 0 OR error_count > 0 OR partial_tail_bytes > 0"
            ).fetchall()
        ]
        ambiguous_sources = [
            dict(r) for r in con.execute(
                "SELECT source_id, project_id, source_kind, alias, status FROM sources "
                "WHERE status != 'ACTIVE'"
            ).fetchall()
        ]
        conflicted_receipts = [
            dict(r) for r in con.execute(
                "SELECT project_id, source_id, receipt_id, task_id, conflict_status, conflict_detail "
                "FROM build_receipt_refs WHERE conflict_status IS NOT NULL"
            ).fetchall()
        ]
        healthy = (
            integrity == 'ok'
            and not stale_cursors
            and not ambiguous_sources
            and not conflicted_receipts
        )
        return dict(
            status='OK' if healthy else 'DEGRADED',
            db_health='OK' if integrity == 'ok' else 'CORRUPT',
            source_health='OK' if (not stale_cursors and not ambiguous_sources and not conflicted_receipts) else 'DEGRADED',
            home=str(home),
            db=str(p),
            schema_version=schema_ver,
            journal_mode=journal,
            foreign_keys=bool(fk),
            integrity_check=integrity,
            counts=counts,
            stale_or_degraded_cursors=stale_cursors,
            non_active_sources=ambiguous_sources,
            conflicted_receipts=conflicted_receipts,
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
        _require_schema_v2(con)
        proj = con.execute('SELECT * FROM projects WHERE project_id=?', (pid,)).fetchone()
        require(proj is not None, 'unknown project_id')
        wts = [dict(r) for r in con.execute(
            'SELECT * FROM worktrees WHERE project_id=? ORDER BY worktree_id', (pid,)
        ).fetchall()]
        srcs = [dict(r) for r in con.execute(
            'SELECT * FROM sources WHERE project_id=? ORDER BY source_kind, source_id', (pid,)
        ).fetchall()]
        cursors = [dict(r) for r in con.execute(
            'SELECT * FROM import_cursors WHERE project_id=? ORDER BY source_id', (pid,)
        ).fetchall()]
        task_counts = {
            r['state']: r['cnt'] for r in con.execute(
                "SELECT state, COUNT(*) AS cnt FROM task_projection "
                "WHERE project_id=? AND row_state='ACTIVE' GROUP BY state", (pid,)
            ).fetchall()
        }
        stale_counts = {
            r['row_state']: r['cnt'] for r in con.execute(
                'SELECT row_state, COUNT(*) AS cnt FROM task_projection WHERE project_id=? GROUP BY row_state', (pid,)
            ).fetchall()
        }
        return dict(
            status='OK',
            project=dict(proj),
            worktrees=wts,
            sources=srcs,
            task_counts=task_counts,
            task_row_states=stale_counts,
            cursors=cursors,
            projection=True,
            authority='legacy_read_only',
            claim_enabled=False,
            schema_version=SCHEMA_VERSION,
        )
    finally:
        con.close()


def agent_list(home, project_id, *, limit=DEFAULT_PAGE_LIMIT,
               stale_after_seconds=DEFAULT_STALE_AFTER_SECONDS, now_iso=None):
    pid = stable_id(project_id, 'project_id')
    lim = _clamp_limit(limit)
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        all_agents = [dict(r) for r in con.execute(
            'SELECT * FROM agents WHERE project_id=? ORDER BY agent_instance_id', (pid,)
        ).fetchall()]
        enriched = []
        reg_chiefs = 0
        verified_chiefs = 0
        active_chiefs = 0
        monitors = 0
        stale_cnt = 0
        unknown_cnt = 0
        conflict_cnt = 0
        member_ids = set()
        for r in all_agents:
            norm = normalize_agent_status(
                r.get('status'), heartbeat_at=r.get('heartbeat_at'),
                last_seen=r.get('last_seen'), now_iso=now_iso,
                stale_after_seconds=stale_after_seconds,
            )
            r.update(norm)
            r['read_only'] = bool(r.get('read_only'))
            r['managed'] = (r.get('source') == 'operator_registered')
            if r.get('member_id'):
                member_ids.add(r['member_id'])
            if r.get('role_status') == 'CONFLICT':
                conflict_cnt += 1
            if r.get('mode') == 'monitor' or r['read_only']:
                monitors += 1
            elif r.get('role') == 'chief':
                reg_chiefs += 1
                if r.get('role_status', 'VERIFIED') == 'VERIFIED':
                    verified_chiefs += 1
                if norm['display_status'] in ('RUNNING', 'WAITING_TOOL', 'WAITING_USER', 'WAIT_HUMAN', 'IDLE'):
                    active_chiefs += 1
            if norm['display_status'] == 'STALE':
                stale_cnt += 1
            if norm['display_status'] == 'UNKNOWN' or r.get('role') == 'UNKNOWN':
                unknown_cnt += 1
            enriched.append(r)

        sessions = [dict(r) for r in con.execute(
            'SELECT * FROM sessions WHERE project_id=? ORDER BY observed_at DESC, source_id, session_id LIMIT ?',
            (pid, lim),
        ).fetchall()]
        for s in sessions:
            s.update(normalize_agent_status(
                s.get('status'), last_seen=s.get('observed_at'),
                now_iso=now_iso, stale_after_seconds=stale_after_seconds,
            ))
            s['composite_id'] = f"{s['project_id']}:{s['source_id']}:{s['session_id']}"
            if not s.get('role'):
                s['role'] = 'UNKNOWN'

        return dict(
            status='OK', project_id=pid,
            agents=enriched[:lim], total_agents=len(enriched),
            sessions=sessions,
            coverage=dict(
                scope='single_host_sqlite_wal',
                registered_chiefs=reg_chiefs,
                registered_verified_chiefs=verified_chiefs,
                observed_active_chiefs=active_chiefs,
                monitor_observers=monitors,
                stale_count=stale_cnt,
                unknown_count=unknown_cnt,
                conflict_count=conflict_cnt,
                unique_members=len(member_ids),
            ),
            projection=True, claim_enabled=False, schema_version=SCHEMA_VERSION,
        )
    finally:
        con.close()


def task_list(home, project_id, *, state=None, source_id=None, include_stale=True, limit=DEFAULT_PAGE_LIMIT, offset=0):
    pid = stable_id(project_id, 'project_id')
    lim = _clamp_limit(limit)
    off = max(0, int(offset))
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        clauses = ['project_id=?']
        params = [pid]
        if state:
            clauses.append('state=?')
            params.append(state)
        if source_id:
            clauses.append('source_id=?')
            params.append(stable_id(source_id, 'source_id'))
        if not include_stale:
            clauses.append("row_state='ACTIVE'")
        where = ' AND '.join(clauses)
        rows = [dict(r) for r in con.execute(
            f'SELECT * FROM task_projection WHERE {where} ORDER BY task_id, source_id LIMIT ? OFFSET ?',
            (*params, lim, off),
        ).fetchall()]
        return dict(status='OK', project_id=pid, tasks=rows, limit=lim, offset=off,
                    projection=True, authority='legacy_read_only', claim_enabled=False,
                    schema_version=SCHEMA_VERSION)
    finally:
        con.close()


def task_show(home, project_id, task_id, *, source_id=None):
    pid = stable_id(project_id, 'project_id')
    tid = stable_id(task_id, 'task_id')
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        if source_id:
            sid = stable_id(source_id, 'source_id')
            rows = [dict(r) for r in con.execute(
                'SELECT * FROM task_projection WHERE project_id=? AND task_id=? AND source_id=?',
                (pid, tid, sid),
            ).fetchall()]
            attempts = [dict(r) for r in con.execute(
                'SELECT * FROM dispatch_attempts WHERE project_id=? AND task_id=? AND source_id=? '
                'ORDER BY dispatch_id, attempt_no LIMIT 50',
                (pid, tid, sid),
            ).fetchall()]
        else:
            rows = [dict(r) for r in con.execute(
                'SELECT * FROM task_projection WHERE project_id=? AND task_id=? ORDER BY source_id',
                (pid, tid),
            ).fetchall()]
            attempts = [dict(r) for r in con.execute(
                'SELECT * FROM dispatch_attempts WHERE project_id=? AND task_id=? '
                'ORDER BY source_id, dispatch_id, attempt_no LIMIT 50',
                (pid, tid),
            ).fetchall()]
        builds = [dict(r) for r in con.execute(
            'SELECT * FROM build_receipt_refs WHERE project_id=? AND task_id=? ORDER BY updated_at DESC LIMIT 20',
            (pid, tid),
        ).fetchall()]
        ambiguous = len(rows) > 1 and source_id is None
        return dict(
            status='OK' if rows or builds or attempts else 'NOT_FOUND',
            project_id=pid,
            task_id=tid,
            ambiguous_sources=ambiguous,
            projections=rows,
            dispatch_attempts=attempts,
            build_receipts=builds,
            projection=True,
            authority='legacy_read_only',
            claim_enabled=False,
            schema_version=SCHEMA_VERSION,
        )
    finally:
        con.close()


def events_query(home, project_id, *, after_seq=0, task_id=None, goal_id=None,
                 dispatch_id=None, source_id=None, session_id=None, kind=None,
                 limit=DEFAULT_PAGE_LIMIT, sanitize=True):
    pid = stable_id(project_id, 'project_id')
    lim = _clamp_limit(limit)
    after = max(0, int(after_seq))
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        bounds = con.execute(
            'SELECT MIN(seq) AS min_seq, MAX(seq) AS max_seq, COUNT(*) AS cnt FROM event_projection WHERE project_id=?',
            (pid,),
        ).fetchone()
        min_seq = bounds['min_seq']
        max_seq = bounds['max_seq'] or 0
        reset_required = bool(after > 0 and min_seq is not None and after < (min_seq - 1))

        clauses = ['project_id=?', 'seq>?']
        params = [pid, after]
        if task_id:
            clauses.append('task_id=?')
            params.append(stable_id(task_id, 'task_id'))
        if goal_id:
            clauses.append('goal_id=?')
            params.append(stable_id(goal_id, 'goal_id'))
        if dispatch_id:
            clauses.append('dispatch_id=?')
            params.append(stable_id(dispatch_id, 'dispatch_id'))
        if source_id:
            clauses.append('source_id=?')
            params.append(stable_id(source_id, 'source_id'))
        if session_id:
            clauses.append('session_id=?')
            params.append(stable_id(session_id, 'session_id'))
        if kind:
            clauses.append('kind=?')
            params.append(str(kind))
        where = ' AND '.join(clauses)
        rows = [dict(r) for r in con.execute(
            f'SELECT * FROM event_projection WHERE {where} ORDER BY seq LIMIT ?',
            (*params, lim),
        ).fetchall()]
        if sanitize:
            for r in rows:
                r['summary_json'] = sanitize_untrusted_text(r.get('summary_json', ''), 1024)
                r['evidence_ref'] = f"event:{r['event_id']}"
                r['authority_origin'] = 'validated_runtime_event'
        next_cursor = rows[-1]['seq'] if rows else max(after, 0)
        return dict(
            status='RESET_REQUIRED' if reset_required else 'OK',
            reset_required=reset_required,
            project_id=pid,
            events=rows,
            min_available_seq=min_seq,
            max_seq=max_seq,
            next_cursor=next_cursor,
            limit=lim,
            projection=True,
            schema_version=SCHEMA_VERSION,
        )
    finally:
        con.close()


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()
