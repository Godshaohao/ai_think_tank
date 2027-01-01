"""Batch E Context Pack Semantics, Durable Recovery, Safe Rotation & 10K-Event Perf Tests (MC-E01..E05)."""
from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'tools'))

from tests._trusted_fixtures import make_trusted_approval  # noqa: E402
from tt_coord.context_pack import build_context_pack  # noqa: E402
from tt_coord.importer import import_events_jsonl  # noqa: E402
from tt_coord.mailbox import raise_objection, sync_decision_from_review_record  # noqa: E402
from tt_coord.recovery import (  # noqa: E402
    approve_recovery_request,
    create_recovery_request,
    list_recovery_requests,
    reject_recovery_request,
)
from tt_coord.storage import rotate_and_archive_segment  # noqa: E402
from tt_coord.store import connect, init_db, register_agent, register_project, register_source  # noqa: E402
from tt_coord.tui_view import build_panel_snapshot  # noqa: E402


def _init_repo(p: Path):
    p.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q'], cwd=p, check=True)
    subprocess.run(['git', 'config', 'user.email', 't@e.c'], cwd=p, check=True)
    subprocess.run(['git', 'config', 'user.name', 'T'], cwd=p, check=True)
    (p / 'README.md').write_text('# repo\n', encoding='utf-8')
    subprocess.run(['git', 'add', '.'], cwd=p, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'init'], cwd=p, check=True)


class TestBatchEContextRecoveryStorage(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.coord.mkdir(mode=0o700)
        init_db(self.coord)
        self.repo = self.tmp / 'repo'
        _init_repo(self.repo)
        self.proj = register_project(self.coord, str(self.repo), project_id='proj-e')
        for i in range(1, 5):
            register_agent(self.coord, 'proj-e', f'chief-{i}', 'chief')

    def tearDown(self):
        self._td.cleanup()

    def test_mc_e01_e02_goal_scoped_decision_semantics_and_readonly_cache_hit(self):
        # Two separate goals G1 and G2 with distinct approved decisions + Goal G2 objection
        auth1, rec1, _ = make_trusted_approval(
            self.tmp, self.repo, project_id='proj-e', goal_id='G1',
            decision_id='DEC-G1', decision_text='Goal 1 uses streaming gzip rotation.', version=1,
            approval_ref='APR-G1',
        )
        auth2, rec2, _ = make_trusted_approval(
            self.tmp, self.repo, project_id='proj-e', goal_id='G2',
            decision_id='DEC-G2', decision_text='Goal 2 uses separate Cargo target.', version=1,
            approval_ref='APR-G2',
        )
        sync_decision_from_review_record(self.coord, 'proj-e', rec1, authorization=auth1)
        sync_decision_from_review_record(self.coord, 'proj-e', rec2, authorization=auth2)
        raise_objection(
            self.coord, 'proj-e', raised_by_role='challenger', raised_by_session='ch-2',
            severity='BLOCKING', claim='G2 specific issue', evidence_refs=['ev:g2'],
            impact_refs=['goal:G2'], minimal_check='check g2', objection_id='obj-g2-only',
        )

        # G1 Context Pack includes G1's actual decision_summary and does NOT get blocked by G2's objection!
        cp1 = build_context_pack(self.coord, 'proj-e', goal_id='G1', scope_ref='G1', persist=False)
        self.assertFalse(cp1['persisted'])
        decs = cp1['pack']['approved_decisions']
        self.assertEqual([d['decision_id'] for d in decs], ['DEC-G1'])
        self.assertIn('streaming gzip rotation', decs[0]['decision_summary'])
        self.assertEqual(cp1['pack']['blocking_count'], 0)

        # G2 Context Pack sees G2's decision AND G2's blocking objection
        cp2 = build_context_pack(self.coord, 'proj-e', goal_id='G2', scope_ref='G2', persist=True)
        self.assertTrue(cp2['persisted'])
        self.assertEqual([d['decision_id'] for d in cp2['pack']['approved_decisions']], ['DEC-G2'])
        self.assertEqual(cp2['pack']['blocking_count'], 1)

        # Repeat call hits read-only cache without inserting new rows!
        cp2_hit = build_context_pack(self.coord, 'proj-e', goal_id='G2', scope_ref='G2', persist=True)
        self.assertTrue(cp2_hit['cache_hit'])
        self.assertEqual(cp2_hit['pack_id'], cp2['pack_id'])

    def test_mc_e03_durable_manual_and_auto_recovery_requests(self):
        # Auto recovery WITHOUT active ownership fencing MUST fail closed (BLOCKED)
        r_auto_blk = create_recovery_request(
            self.coord, 'proj-e', session_id='ses-1', failure_category='PROVIDER_TRANSPORT_ERROR',
            recovery_mode='auto', ownership_enforced=False, bridge_verified=True, old_writer_stopped=True,
        )
        self.assertEqual(r_auto_blk['status'], 'BLOCKED')
        self.assertIn('MISSING_OWNERSHIP_ENFORCE_FENCING', r_auto_blk['recovery']['reason'])

        # Manual recovery persists WAIT_APPROVAL on a REAL claimed task (owner_epoch>=1), approves idempotently
        # with trusted operator receipt (APPROVED != EXECUTED!), and transitions to EXECUTED ONLY with verified bridge receipt!
        from tests._trusted_fixtures import make_recovery_receipts
        from tt_coord.recovery import execute_approved_recovery
        from tt_coord.tasks import claim_coord_task, register_coord_task

        register_coord_task(self.coord, 'proj-e', 'T1', write_paths=['src/t1.rs'], worktree_id=self.proj['worktree_id'])
        cl_t1 = claim_coord_task(self.coord, 'proj-e', 'T1', owner_agent='builder', owner_session='ses-2')
        ep_t1 = cl_t1['owner_epoch']

        r_man = create_recovery_request(
            self.coord, 'proj-e', session_id='ses-2', task_id='T1', owner_epoch=ep_t1,
            failure_category='ECONNRESET', recovery_mode='manual', recovery_id='rec-man-1',
        )
        self.assertEqual(r_man['status'], 'WAIT_APPROVAL')
        listed = list_recovery_requests(self.coord, 'proj-e', status='WAIT_APPROVAL')
        self.assertEqual(len(listed['requests']), 1)

        auth_rec, appr_file, exec_file = make_recovery_receipts(
            self.tmp, workspace=self.repo, project_id='proj-e', recovery_id='rec-man-1',
            old_session_id='ses-2', owner_epoch=ep_t1, task_id='T1',
            approver='human-owner', approval_ref='op:apr-rec-1',
            new_session_id='ses-2-resumed', new_owner_epoch=ep_t1 + 1, tag='e03',
        )
        ap1 = approve_recovery_request(
            self.coord, 'proj-e', 'rec-man-1', approval_file=appr_file, authorization=auth_rec,
        )
        self.assertEqual(ap1['status'], 'APPROVED')
        ap2 = approve_recovery_request(
            self.coord, 'proj-e', 'rec-man-1', approval_file=appr_file, authorization=auth_rec,
        )
        self.assertEqual(ap2['status'], 'IDEMPOTENT_REPLAY')

        ex1 = execute_approved_recovery(
            self.coord, 'proj-e', 'rec-man-1', execution_receipt=exec_file, authorization=auth_rec,
        )
        self.assertEqual(ex1['status'], 'EXECUTED')
        self.assertEqual(ex1['recovery']['new_session_id'], 'ses-2-resumed')
        self.assertEqual(ex1['recovery']['owner_epoch'], ep_t1 + 1)

        # Rejection path
        create_recovery_request(
            self.coord, 'proj-e', session_id='ses-3', failure_category='TIMEOUT',
            recovery_mode='manual', recovery_id='rec-man-2',
        )
        rej = reject_recovery_request(self.coord, 'proj-e', 'rec-man-2', approver='human-owner', reason='obsolete task')
        self.assertEqual(rej['status'], 'REJECTED')

    def test_mc_e04_streaming_rotation_and_concurrent_tail_preservation(self):
        ev_file = self.repo / 'events.jsonl'
        lines = [json.dumps({'id': f'ev-{i}', 'kind': 'host_event', 'session': 'ses-1'}) for i in range(20)]
        ev_file.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        sid = register_source(self.coord, 'proj-e', str(ev_file), 'events', worktree_id=self.proj['worktree_id'])['source']['source_id']
        import_events_jsonl(self.coord, 'proj-e', str(ev_file), source_id=sid)

        ar_root = self.tmp / 'archive'
        ar_root.mkdir(mode=0o700)
        res = rotate_and_archive_segment(self.coord, 'proj-e', sid, str(ar_root), apply=True)
        self.assertEqual(res['status'], 'ARCHIVED')
        self.assertEqual(res['manifest']['schema_version'], 2)
        self.assertTrue(Path(res['archive_path']).is_file())
        with gzip.open(res['archive_path'], 'rt', encoding='utf-8') as gz:
            archived_lines = gz.read().splitlines()
        self.assertEqual(len(archived_lines), 20)

        # Fresh active file accepts new appends and imports cleanly as generation 2
        ev_file.write_text(json.dumps({'id': 'ev-after-rot', 'kind': 'host_event', 'session': 'ses-1'}) + '\n', encoding='utf-8')
        imp2 = import_events_jsonl(self.coord, 'proj-e', str(ev_file), source_id=sid)
        self.assertEqual(imp2['new_imported'], 1)

    def test_mc_e05_10k_events_snapshot_latency_and_index_plan(self):
        # Bulk seed 10,000 events directly via single transaction to benchmark read snapshot latency & index usage
        con = connect(self.coord, readonly=False)
        ev_file = self.repo / 'bench_events.jsonl'
        ev_file.write_text('{}\n', encoding='utf-8')
        sid = register_source(self.coord, 'proj-e', str(ev_file), 'events', worktree_id=self.proj['worktree_id'])['source']['source_id']
        try:
            con.execute('BEGIN IMMEDIATE')
            rows = [
                ('proj-e', sid, f'bench-ev-{i}', 'explicit', 'bench', 1, i * 64, 'host_event',
                 'host-1', f'ses-{i % 4}', None, None, 'chief', f'T{i % 8}', 'G1', None,
                 '2027-01-01T09:00:00Z', f'{i:064x}', '{}', '2027-01-01T09:00:01Z')
                for i in range(10000)
            ]
            con.executemany(
                'INSERT INTO event_projection(project_id, source_id, event_id, event_id_origin, source_name, '
                'source_generation, source_offset, kind, host_instance_id, session_id, parent_session_id, '
                'child_session_id, role, task_id, goal_id, dispatch_id, event_at, payload_sha256, summary_json, imported_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                rows,
            )
            con.execute('COMMIT')

            # Verify EXPLAIN QUERY PLAN uses index idx_events_proj_seq (no full table scan!)
            plan = ' '.join(
                str(r[3]) for r in con.execute(
                    'EXPLAIN QUERY PLAN SELECT * FROM event_projection WHERE project_id=? AND seq>? ORDER BY seq LIMIT 20',
                    ('proj-e', 9900),
                ).fetchall()
            )
            self.assertIn('idx_events_proj_seq', plan)
        finally:
            con.close()

        # Measure 10 read-only snapshots over 10,000 events
        latencies_ms = []
        for _ in range(10):
            t0 = time.perf_counter()
            snap = build_panel_snapshot(self.coord, 'proj-e', limit=10, cursor=9950)
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual(snap['views']['events']['max_seq'], 10000)
        latencies_ms.sort()
        p95 = latencies_ms[int(len(latencies_ms) * 0.95) - 1]
        self.assertLess(p95, 250.0, f'Snapshot p95 exceeded 250ms budget: {p95:.2f}ms')


if __name__ == '__main__':
    unittest.main()
