"""Storage Manager & Runtime Ledger Migration (P1: STORE-01..STORE-06).

Guarantees:
  - Never modifies/truncates/gzips active events.jsonl or live coord.sqlite in-place.
  - Never deletes hot state (active tasks, open/blocking objections, pending recovery, approved decisions).
  - Segment archiving verifies import cursor confirmation + decompress SHA-256 before reclaiming sealed copy.
  - Backup uses SQLite Online Backup API + integrity_check + foreign_key_check; restore requires a new empty target dir.
  - Runtime ledger migration checks active *.lock files and BLOCKS if an old writer is active.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import uuid

from tt_build.project import require
from tt_build.state import local, private
from .store import SCHEMA_VERSION, connect, coord_home, db_path, sha256_bytes, stable_id, utc_now


def _dir_bytes(root):
    p = Path(root)
    if not p.exists():
        return 0
    total = 0
    for cur, _, files in os.walk(p, followlinks=False):
        for fn in files:
            fp = Path(cur) / fn
            try:
                st = os.lstat(fp)
                if stat.S_ISREG(st.st_mode):
                    total += st.st_size
            except OSError:
                continue
    return total


def storage_status(home, *, runtime_root=None, archive_root=None, backup_root=None,
                   project_id=None, budget_mib=512, warn_pct=70, soft_pct=85, crit_pct=95):
    """Report categorized disk usage, WAL size, free space, and quota pressure without mutating disk."""
    h = Path(home)
    db = db_path(h)
    wal = Path(str(db) + '-wal')
    shm = Path(str(db) + '-shm')
    db_bytes = db.stat().st_size if db.is_file() else 0
    wal_bytes = wal.stat().st_size if wal.is_file() else 0
    shm_bytes = shm.stat().st_size if shm.is_file() else 0

    rt_bytes = _dir_bytes(runtime_root) if runtime_root else 0
    ar_bytes = _dir_bytes(archive_root) if archive_root else 0
    bk_bytes = _dir_bytes(backup_root) if backup_root else _dir_bytes(h / 'backups')
    active_bytes = db_bytes + wal_bytes + shm_bytes + rt_bytes

    budget_bytes = max(1, int(budget_mib)) * 1024 * 1024
    pct = round((active_bytes / budget_bytes) * 100.0, 2)
    pressure = (
        'CRITICAL' if pct >= crit_pct
        else 'SOFT_LIMIT' if pct >= soft_pct
        else 'WARN' if pct >= warn_pct
        else 'OK'
    )

    probe = h if h.exists() else h.parent
    sv = os.statvfs(str(probe))
    free_bytes = sv.f_bavail * sv.f_frsize

    # Hot state protection counts (read-only)
    hot_counts = {}
    if db.is_file():
        con = connect(h, readonly=True)
        try:
            hot_counts = {
                'active_coord_tasks': con.execute(
                    "SELECT COUNT(*) FROM coord_tasks WHERE state IN ('CLAIMED','WORKING','SUBMITTED','VERIFYING')"
                ).fetchone()[0],
                'open_objections': con.execute(
                    "SELECT COUNT(*) FROM objections WHERE status IN ('OPEN','ACKNOWLEDGED','DEFERRED')"
                ).fetchone()[0],
                'approved_decisions': con.execute(
                    "SELECT COUNT(*) FROM decision_refs WHERE status='APPROVED'"
                ).fetchone()[0],
                'pending_reviews': con.execute(
                    "SELECT COUNT(*) FROM review_requests WHERE status IN ('DUE','INTENT','RESULT_UNKNOWN')"
                ).fetchone()[0],
            }
        finally:
            con.close()

    return dict(
        status=pressure,
        project_id=project_id,
        attribution_note='Single shared SQLite DB pages cannot be attributed byte-exact per project; DB/WAL reported as shared host total.',
        bytes=dict(
            coord_db=db_bytes,
            coord_wal=wal_bytes,
            coord_shm=shm_bytes,
            runtime_state=rt_bytes,
            archive=ar_bytes,
            backups=bk_bytes,
            active_total=active_bytes,
            free_disk=free_bytes,
        ),
        budget=dict(
            active_budget_mib=int(budget_mib),
            active_usage_pct=pct,
            warn_pct=warn_pct,
            soft_limit_pct=soft_pct,
            critical_pct=crit_pct,
            pressure=pressure,
        ),
        hot_state_protected=hot_counts,
        recommended_action=(
            'PAUSE_OPTIONAL_WRITES_AND_ARCHIVE' if pressure == 'CRITICAL'
            else 'ARCHIVE_SEALED_SEGMENTS_AND_CHECKPOINT' if pressure == 'SOFT_LIMIT'
            else 'MONITOR' if pressure == 'WARN'
            else 'NONE'
        ),
    )


def rotate_and_archive_segment(home, project_id, source_id, archive_root, *, apply=False):
    """Seal an already-fully-imported JSONL event file, compress with gzip, verify SHA-256, and archive."""
    pid = stable_id(project_id, 'project_id')
    sid = stable_id(source_id, 'source_id')
    ar_root = Path(archive_root)
    require(ar_root.is_absolute() and not ar_root.is_symlink(), 'archive_root must be canonical non-symlink absolute path')
    local(ar_root)

    con = connect(home, readonly=True)
    try:
        src = con.execute('SELECT * FROM sources WHERE project_id=? AND source_id=?', (pid, sid)).fetchone()
        require(src is not None, f'unknown source_id={sid} for project={pid}')
        require(src['source_kind'] == 'events', 'segment archiving applies only to events JSONL sources')
        cur = con.execute('SELECT * FROM import_cursors WHERE project_id=? AND source_id=?', (pid, sid)).fetchone()
        require(cur is not None, 'cannot archive events source before initial import cursor exists')
    finally:
        con.close()

    src_path = Path(src['canonical_path'])
    require(src_path.is_file() and not src_path.is_symlink(), f'unsafe events source: {src_path}')
    st = os.lstat(src_path)
    # SAFETY (§4.3): Refuse archiving unless importer confirmed every byte with zero conflicts/partial tail!
    require(cur['status'] == 'OK' and cur['conflict_flag'] == 0 and cur['partial_tail_bytes'] == 0,
            f"CURSOR_NOT_CLEAN: refusing archive (status={cur['status']}, conflict={cur['conflict_flag']}, partial={cur['partial_tail_bytes']})")
    require(cur['source_inode'] == st.st_ino and cur['byte_offset'] == st.st_size,
            f"UNIMPORTED_BYTES_PENDING: cursor offset={cur['byte_offset']} != file size={st.st_size}; import first")
    require(st.st_size > 0, 'events file is empty; nothing to rotate/archive')

    seg_id = f"seg-{uuid.uuid4().hex[:12]}"
    proj_ar = ar_root / pid
    gz_target = proj_ar / f'{sid}-{seg_id}.jsonl.gz'
    mf_target = proj_ar / f'{sid}-{seg_id}.manifest.json'

    if not apply:
        return dict(
            status='DRY_RUN',
            applied=False,
            project_id=pid,
            source_id=sid,
            source_path=str(src_path),
            sealed_bytes=st.st_size,
            imported_offset=cur['byte_offset'],
            planned_archive=str(gz_target),
            planned_manifest=str(mf_target),
        )

    os.umask(0o077)
    private(ar_root)
    proj_ar.mkdir(mode=0o700, parents=True, exist_ok=True)

    # Acquire exclusive non-blocking rotation lock so concurrent rotators never collide (E3).
    import fcntl
    import hashlib
    lock_path = src_path.with_name(f'{src_path.name}.rotate.lock')
    lock_fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('ROTATION_LOCK_BUSY: another rotator holds the segment lock') from exc

        # Re-stat under lock to ensure inode/size still valid before atomic rename.
        st_locked = os.lstat(src_path)
        require(st_locked.st_ino == st.st_ino, 'ROTATION_INODE_CHANGED: source rotated concurrently')
        require(st_locked.st_size >= cur['byte_offset'], 'ROTATION_TRUNCATED: file shrank below cursor offset')

        sealed_path = src_path.with_name(f'{src_path.name}.{seg_id}.sealed')
        os.rename(src_path, sealed_path)
        # Immediately create fresh active file so concurrent/future appends land on a new inode cleanly.
        fd_new = os.open(str(src_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd_new)

        # Post-seal check (E3): if a writer appended bytes between cursor read and rename, NEVER lose them!
        sealed_size = os.lstat(sealed_path).st_size
        trailing_captured = 0
        if sealed_size > cur['byte_offset']:
            # Verify trailing bytes end with clean newline; otherwise keep sealed file intact for recovery!
            with sealed_path.open('rb') as sf:
                sf.seek(cur['byte_offset'])
                tail = sf.read()
            if not tail.endswith(b'\n'):
                raise ValueError(
                    f'PARTIAL_CONCURRENT_TAIL: {len(tail)} unterminated bytes appended before seal; '
                    f'keeping sealed file intact at {sealed_path}'
                )
            # Import trailing lines via the standard importer against the sealed file (or append to active + re-import)
            # Cleanest zero-loss approach: import trailing JSONL lines directly into event_projection with same source_id!
            from .importer import import_events_jsonl
            # Re-point importer cleanly by checking valid JSON lines first; if any bad JSON, abort and preserve sealed_path!
            for raw_ln in tail.splitlines():
                if raw_ln.strip():
                    json.loads(raw_ln.decode('utf-8'))
            # Append trailing clean lines onto the fresh active file so standard importer ingests them on next import!
            with src_path.open('ab') as af:
                af.write(tail)
                af.flush()
                os.fsync(af.fileno())
            # Truncate sealed file back to the exact confirmed_offset so sealed archive contains ONLY already-imported bytes!
            with sealed_path.open('r+b') as sf:
                sf.truncate(cur['byte_offset'])
                sf.flush()
                os.fsync(sf.fileno())
            trailing_captured = len(tail)

        # Streaming SHA-256 + streaming gzip compression (zero whole-file RAM load, E3!).
        orig_hasher = hashlib.sha256()
        orig_len = 0
        tmp_gz = proj_ar / f'.{sid}-{seg_id}.jsonl.gz.tmp'
        with sealed_path.open('rb') as src_f, gzip.open(tmp_gz, 'wb', compresslevel=6) as gz:
            while True:
                chunk = src_f.read(65536)
                if not chunk:
                    break
                orig_hasher.update(chunk)
                orig_len += len(chunk)
                gz.write(chunk)
        os.chmod(tmp_gz, 0o600)
        orig_sha = orig_hasher.hexdigest()

        # Streaming decompression SHA-256 verification BEFORE promoting/deleting sealed file!
        dec_hasher = hashlib.sha256()
        with gzip.open(tmp_gz, 'rb') as gz:
            while True:
                chunk = gz.read(65536)
                if not chunk:
                    break
                dec_hasher.update(chunk)
        require(dec_hasher.hexdigest() == orig_sha, 'ARCHIVE_VERIFY_FAILED: decompressed SHA-256 mismatch')

        ar_hasher = hashlib.sha256()
        with tmp_gz.open('rb') as gzf:
            while True:
                chunk = gzf.read(65536)
                if not chunk:
                    break
                ar_hasher.update(chunk)
        ar_sha = ar_hasher.hexdigest()
        os.replace(tmp_gz, gz_target)
        manifest = dict(
            schema_version=2,
            project_id=pid,
            worktree_id=src['worktree_id'],
            host_instance_id=src['host_instance_id'],
            source_id=sid,
            generation=cur['generation'],
            segment_id=seg_id,
            original_bytes=orig_len,
            archive_bytes=gz_target.stat().st_size,
            original_sha256=orig_sha,
            archive_sha256=ar_sha,
            archive_file=gz_target.name,
            closed_at=utc_now(),
            imports_confirmed=True,
            confirmed_offset=cur['byte_offset'],
            trailing_bytes_preserved_to_active=trailing_captured,
        )
        mf_target.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        os.chmod(mf_target, 0o600)
        sealed_path.unlink()

        return dict(
            status='ARCHIVED',
            applied=True,
            archive_path=str(gz_target),
            manifest_path=str(mf_target),
            trailing_bytes_preserved=trailing_captured,
            manifest=manifest,
        )
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def backup_coord_db(home, backup_root, *, apply=False):
    """Create a consistent SQLite Online Backup snapshot and verify integrity + foreign keys."""
    h = Path(home)
    src_db = db_path(h)
    require(src_db.is_file(), 'coord database not initialized')
    broot = Path(backup_root)
    require(broot.is_absolute() and not broot.is_symlink(), 'backup_root must be canonical non-symlink absolute path')
    local(broot)
    bfile = broot / f'coord-backup-{uuid.uuid4().hex[:12]}.sqlite'
    if not apply:
        return dict(status='DRY_RUN', applied=False, source_db=str(src_db), planned_backup=str(bfile))

    os.umask(0o077)
    private(broot)
    src = sqlite3.connect(f'file:{src_db}?mode=ro', uri=True)
    dst = sqlite3.connect(str(bfile))
    try:
        src.backup(dst)
        ic = dst.execute('PRAGMA integrity_check').fetchone()[0]
        fk = dst.execute('PRAGMA foreign_key_check').fetchall()
        ver = dst.execute('PRAGMA user_version').fetchone()[0]
        require(ic == 'ok', f'backup integrity_check failed: {ic}')
        require(not fk, f'backup foreign_key_check failed: {fk}')
        counts = {
            t: dst.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]
            for t in ('projects', 'worktrees', 'sources', 'task_projection', 'event_projection', 'decision_refs', 'objections')
        }
    finally:
        dst.close()
        src.close()
    os.chmod(bfile, 0o600)
    bsha = sha256_bytes(bfile.read_bytes())
    return dict(
        status='BACKED_UP',
        applied=True,
        backup_path=str(bfile),
        backup_sha256=bsha,
        schema_version=ver,
        integrity_check='ok',
        counts=counts,
    )


def verify_backup(backup_path):
    bp = Path(backup_path)
    require(bp.is_absolute() and bp.is_file() and not bp.is_symlink(), f'invalid backup file: {bp}')
    con = sqlite3.connect(f'file:{bp}?mode=ro', uri=True)
    try:
        ic = con.execute('PRAGMA integrity_check').fetchone()[0]
        fk = con.execute('PRAGMA foreign_key_check').fetchall()
        ver = con.execute('PRAGMA user_version').fetchone()[0]
        require(ic == 'ok' and not fk, f'backup verification failed: ic={ic} fk={fk}')
        return dict(status='VERIFIED', backup_path=str(bp), schema_version=ver,
                    integrity_check=ic, backup_sha256=sha256_bytes(bp.read_bytes()))
    finally:
        con.close()


def restore_coord_db(backup_path, target_dir, *, apply=False):
    """Restore a verified SQLite backup ONLY into a brand-new empty directory (never overwrites live DB)."""
    ver_info = verify_backup(backup_path)
    tdir = Path(target_dir)
    require(tdir.is_absolute() and not tdir.is_symlink(), 'target_dir must be canonical non-symlink absolute path')
    local(tdir)
    target_db = tdir / 'coord.sqlite'
    require(not target_db.exists(), 'REFUSE_LIVE_OVERWRITE: target_dir already contains coord.sqlite; restore to a new directory')

    if not apply:
        return dict(status='DRY_RUN', applied=False, backup=ver_info, planned_target_db=str(target_db))

    os.umask(0o077)
    private(tdir)
    src = sqlite3.connect(f'file:{backup_path}?mode=ro', uri=True)
    dst = sqlite3.connect(str(target_db))
    try:
        src.backup(dst)
        dst.execute('PRAGMA journal_mode=WAL')
        ic = dst.execute('PRAGMA integrity_check').fetchone()[0]
        require(ic == 'ok', f'restored DB integrity_check failed: {ic}')
    finally:
        dst.close()
        src.close()
    os.chmod(target_db, 0o600)
    return dict(status='RESTORED', applied=True, target_db=str(target_db),
                schema_version=ver_info['schema_version'], integrity_check='ok')


def compact_coord_db(home, *, apply=False, vacuum=False):
    """Safely checkpoint WAL (and optionally VACUUM only if free space >= 2.2x DB size)."""
    h = Path(home)
    db = db_path(h)
    require(db.is_file(), 'coord database not initialized')
    db_size = db.stat().st_size
    wal = Path(str(db) + '-wal')
    wal_size = wal.stat().st_size if wal.is_file() else 0
    sv = os.statvfs(str(h))
    free_bytes = sv.f_bavail * sv.f_frsize
    need_for_vacuum = int(db_size * 2.2)

    if not apply:
        return dict(
            status='DRY_RUN', applied=False,
            db_bytes=db_size, wal_bytes=wal_size, free_bytes=free_bytes,
            vacuum_safe=(free_bytes >= need_for_vacuum),
            planned_ops=['PRAGMA wal_checkpoint(PASSIVE)'] + (['VACUUM'] if vacuum else []),
        )
    if vacuum:
        require(free_bytes >= need_for_vacuum,
                f'INSUFFICIENT_FREE_SPACE_FOR_VACUUM: need {need_for_vacuum}B, have {free_bytes}B')
    con = connect(h, readonly=False)
    try:
        cp = con.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
        if vacuum:
            con.execute('VACUUM')
        return dict(
            status='COMPACTED', applied=True,
            checkpoint=dict(busy=cp[0], log_pages=cp[1], checkpointed_pages=cp[2]),
            vacuumed=bool(vacuum),
        )
    finally:
        con.close()


def migrate_runtime_ledger(old_runtime_dir, new_local_dir, *, apply=False):
    """Migrate legacy workspace runtime-v2 files to a private local dir safely (STORE-03).

    BLOCKS if any *.lock file/dir exists in old_runtime_dir (indicating an active writer).
    Never deletes old_runtime_dir automatically; writes SHA-256 manifest + rollback map.
    """
    old_p = Path(old_runtime_dir)
    new_p = Path(new_local_dir)
    require(old_p.is_absolute() and old_p.is_dir() and not old_p.is_symlink(), f'invalid old_runtime_dir: {old_p}')
    require(new_p.is_absolute() and not new_p.is_symlink(), f'invalid new_local_dir: {new_p}')
    local(new_p)

    # Check active writer locks first!
    locks = sorted(str(p.name) for p in old_p.iterdir() if p.name.endswith('.lock'))
    if locks:
        return dict(
            status='BLOCKED_ACTIVE_WRITER_LOCK',
            applied=False,
            old_runtime_dir=str(old_p),
            active_locks=locks,
            error='Stop all active Runtime V2 writers and clear verified locks before migrating ledger.',
        )

    files = []
    for item in sorted(old_p.iterdir()):
        if item.is_symlink():
            raise ValueError(f'symlink refused in runtime dir: {item}')
        if item.is_file():
            data = item.read_bytes()
            files.append({'name': item.name, 'bytes': len(data), 'sha256': sha256_bytes(data)})

    if not apply:
        return dict(
            status='DRY_RUN', applied=False,
            old_runtime_dir=str(old_p), new_local_dir=str(new_p),
            file_count=len(files), files=files,
        )

    os.umask(0o077)
    private(new_p)
    copied = []
    for entry in files:
        src_f = old_p / entry['name']
        dst_f = new_p / entry['name']
        shutil.copyfile(src_f, dst_f)
        os.chmod(dst_f, 0o600)
        verify_sha = sha256_bytes(dst_f.read_bytes())
        require(verify_sha == entry['sha256'], f"SHA-256 mismatch migrating {entry['name']}")
        copied.append(entry)

    mf = {
        'schema_version': 1,
        'migrated_at': utc_now(),
        'old_runtime_dir': str(old_p),
        'new_local_dir': str(new_p),
        'files': copied,
        'dual_write': False,
        'rollback_note': 'Stop new writer; if no new committed state exists, switch TT_STATE_HOME back to old_runtime_dir.',
    }
    mf_path = new_p / 'migration-manifest.json'
    mf_path.write_text(json.dumps(mf, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.chmod(mf_path, 0o600)
    return dict(status='MIGRATED', applied=True, manifest_path=str(mf_path), file_count=len(copied), files=copied)


def run_storage_cli(argv):
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog='tt storage', allow_abbrev=False)
    subs = parser.add_subparsers(dest='action', required=True)

    for name in ('status', 'quota'):
        p = subs.add_parser(name, allow_abbrev=False)
        p.add_argument('--project', default=None)
        p.add_argument('--runtime-root', default=None)
        p.add_argument('--archive-root', default=None)
        p.add_argument('--backup-root', default=None)
        p.add_argument('--budget-mib', type=int, default=512)
        p.add_argument('--json', dest='as_json', action='store_true', default=True)

    ar = subs.add_parser('archive', allow_abbrev=False)
    ar.add_argument('--project', required=True)
    ar.add_argument('--source-id', required=True)
    ar.add_argument('--archive-root', required=True)
    g1 = ar.add_mutually_exclusive_group()
    g1.add_argument('--dry-run', action='store_true', default=True)
    g1.add_argument('--apply', action='store_true', default=False)

    gc = subs.add_parser('gc', allow_abbrev=False)
    gc.add_argument('--dry-run', action='store_true', required=True)
    gc.add_argument('--project', default=None)

    cp = subs.add_parser('compact', allow_abbrev=False)
    cp.add_argument('--vacuum', action='store_true', default=False)
    g2 = cp.add_mutually_exclusive_group()
    g2.add_argument('--plan', action='store_true', default=True)
    g2.add_argument('--apply', action='store_true', default=False)

    bk = subs.add_parser('backup', allow_abbrev=False)
    bk.add_argument('--backup-root', required=True)
    g3 = bk.add_mutually_exclusive_group()
    g3.add_argument('--dry-run', action='store_true', default=False)
    g3.add_argument('--apply', action='store_true', default=True)

    vf = subs.add_parser('verify', allow_abbrev=False)
    vf.add_argument('--backup-file', required=True)

    rs = subs.add_parser('restore', allow_abbrev=False)
    rs.add_argument('--backup-file', required=True)
    rs.add_argument('--target-dir', required=True)
    g4 = rs.add_mutually_exclusive_group()
    g4.add_argument('--plan', action='store_true', default=True)
    g4.add_argument('--apply', action='store_true', default=False)

    mg = subs.add_parser('migrate-runtime', allow_abbrev=False)
    mg.add_argument('--old-dir', required=True)
    mg.add_argument('--new-dir', required=True)
    g5 = mg.add_mutually_exclusive_group()
    g5.add_argument('--plan', action='store_true', default=True)
    g5.add_argument('--apply', action='store_true', default=False)

    args = parser.parse_args(argv)
    try:
        home = coord_home() if args.action not in ('verify', 'restore', 'migrate-runtime') else None
        if args.action in ('status', 'quota'):
            res = storage_status(home, runtime_root=args.runtime_root, archive_root=args.archive_root,
                                 backup_root=args.backup_root, project_id=args.project, budget_mib=args.budget_mib)
        elif args.action == 'archive':
            res = rotate_and_archive_segment(home, args.project, args.source_id, args.archive_root, apply=bool(args.apply))
        elif args.action == 'gc':
            st = storage_status(home, project_id=args.project)
            res = dict(status='DRY_RUN', applied=False, hot_state_protected=st['hot_state_protected'],
                       reclaimable_note='Hot state is never deleted by GC; archive sealed event segments via `tt storage archive`.')
        elif args.action == 'compact':
            res = compact_coord_db(home, apply=bool(args.apply), vacuum=bool(args.vacuum))
        elif args.action == 'backup':
            res = backup_coord_db(home, args.backup_root, apply=not bool(args.dry_run))
        elif args.action == 'verify':
            res = verify_backup(args.backup_file)
        elif args.action == 'restore':
            res = restore_coord_db(args.backup_file, args.target_dir, apply=bool(args.apply))
        else:
            res = migrate_runtime_ledger(args.old_dir, args.new_dir, apply=bool(args.apply))
        code = 0 if not str(res.get('status', '')).startswith('BLOCKED') else 2
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        res = dict(status='BLOCKED', error=str(exc))
        code = 2
    print(json.dumps(res, ensure_ascii=False))
    return code
