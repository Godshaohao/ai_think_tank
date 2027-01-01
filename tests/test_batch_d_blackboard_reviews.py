"""Batch D Shared Blackboard, Chief-to-Chief Request/Handling & Event-Driven Review Tests (MC-D01..D06)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'tools'))

from tests._trusted_fixtures import make_verifier_receipt  # noqa: E402
from tt_coord.importer import import_events_jsonl  # noqa: E402
from tt_coord.mailbox import (  # noqa: E402
    ack_message,
    inbox,
    list_blackboard,
    list_objections,
    post_blackboard,
    raise_objection,
    respond_objection,
    respond_task_request,
    send_message,
)
from tt_coord.review_scheduler import compute_dedup_active_seconds, evaluate_events_for_reviews  # noqa: E402
from tt_coord.store import init_db, register_agent, register_project, register_source  # noqa: E402
from tt_coord.tasks import claim_coord_task, register_coord_task, transition_coord_task  # noqa: E402


def _init_repo(p: Path):
    p.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q'], cwd=p, check=True)
    subprocess.run(['git', 'config', 'user.email', 't@e.c'], cwd=p, check=True)
    subprocess.run(['git', 'config', 'user.name', 'T'], cwd=p, check=True)
    (p / 'README.md').write_text('# repo\n', encoding='utf-8')
    subprocess.run(['git', 'add', '.'], cwd=p, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'init'], cwd=p, check=True)


class TestBatchDBlackboardAndReviews(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.coord.mkdir(mode=0o700)
        init_db(self.coord)
        self.repo_a = self.tmp / 'repo_a'
        self.repo_b = self.tmp / 'repo_b'
        _init_repo(self.repo_a)
        _init_repo(self.repo_b)
        self.pa = register_project(self.coord, str(self.repo_a), project_id='proj-d')
        self.pb = register_project(self.coord, str(self.repo_b), project_id='proj-other')
        for c in ('chief-a', 'chief-b', 'chief-c', 'chief-d'):
            register_agent(self.coord, 'proj-d', c, 'chief')

    def tearDown(self):
        self._td.cleanup()

    def test_mc_d01_shared_blackboard_threads_idempotency_and_isolation(self):
        p1 = post_blackboard(
            self.coord, 'proj-d', sender_instance='chief-a', sender_role='chief',
            kind='PROPOSAL', topic='api-contract', subject='Schema v5 pagination',
            body={'note': 'use cursor'}, message_id='bb-1',
        )
        self.assertEqual(p1['status'], 'SENT')
        self.assertEqual(p1['visibility'], 'blackboard')

        # Replay identical message_id -> IDEMPOTENT_REPLAY
        p1_dup = post_blackboard(
            self.coord, 'proj-d', sender_instance='chief-a', sender_role='chief',
            kind='PROPOSAL', topic='api-contract', subject='Schema v5 pagination',
            body={'note': 'use cursor'}, message_id='bb-1',
        )
        self.assertEqual(p1_dup['status'], 'IDEMPOTENT_REPLAY')

        # Same message_id with different body -> MESSAGE_ID_CONFLICT
        p1_conf = post_blackboard(
            self.coord, 'proj-d', sender_instance='chief-a', sender_role='chief',
            kind='PROPOSAL', topic='api-contract', subject='Schema v5 pagination',
            body={'note': 'MUTATED'}, message_id='bb-1',
        )
        self.assertEqual(p1_conf['status'], 'MESSAGE_ID_CONFLICT')

        # Threaded reply by chief-b
        post_blackboard(
            self.coord, 'proj-d', sender_instance='chief-b', sender_role='chief',
            kind='OBSERVATION', topic='api-contract', subject='Re: pagination',
            body={'ok': True}, thread_id='bb-1', parent_message_id='bb-1',
        )

        # Read-only listing sees both posts; other project isolated
        bb = list_blackboard(self.coord, 'proj-d', topic='api-contract')
        self.assertEqual(bb['total'], 2)
        self.assertEqual(list_blackboard(self.coord, 'proj-other')['total'], 0)

    def test_mc_d02_d03_chief_to_chief_task_request_ack_vs_accept_and_verified_completion(self):
        req = send_message(
            self.coord, 'proj-d', sender_instance='chief-a', sender_role='chief',
            recipients=['chief-b'], kind='TASK_REQUEST', subject='Implement parser fix',
            body={'task_id': 'T-PARSE', 'scope': ['src/parser.rs']}, message_id='req-100',
        )
        self.assertEqual(req['status'], 'SENT')

        # Read ACK does NOT mean ACCEPTED!
        ack_message(self.coord, 'proj-d', 'req-100', 'chief-b', note='seen')
        ib_b = inbox(self.coord, 'proj-d', 'chief-b')
        self.assertEqual(ib_b['messages'][0]['delivery_status'], 'ACKED')

        # Unauthorized Chief C CANNOT accept Chief B's request!
        with self.assertRaises(ValueError) as ctx:
            respond_task_request(self.coord, 'proj-d', 'req-100', 'chief-c', decision='ACCEPTED')
        self.assertIn('UNAUTHORIZED_RESPONDER', str(ctx.exception))

        # Chief B explicitly negotiates / accepts -> correlated RESPONSE sent to Chief A
        resp = respond_task_request(
            self.coord, 'proj-d', 'req-100', 'chief-b',
            decision='ACCEPTED', reason='Claiming on wt-b',
        )
        self.assertEqual(resp['handling_status'], 'ACCEPTED')
        self.assertEqual(resp['response_message']['correlation_id'], 'req-100')

        # Chief A receives Chief B's RESPONSE in mailbox
        ib_a = inbox(self.coord, 'proj-d', 'chief-a', kind='RESPONSE')
        self.assertEqual(len(ib_a['messages']), 1)
        self.assertEqual(ib_a['messages'][0]['body']['decision'], 'ACCEPTED')

        # Chief B atomically claims, submits, and completes with independent Verifier receipt
        register_coord_task(self.coord, 'proj-d', 'T-PARSE', worktree_id='wt-b', write_paths=['src/parser.rs'])
        cl = claim_coord_task(self.coord, 'proj-d', 'T-PARSE', owner_agent='chief-b', owner_session='ses-b')
        ep = cl['owner_epoch']
        for st in ('WORKING', 'SUBMITTED', 'VERIFYING'):
            transition_coord_task(self.coord, 'proj-d', 'T-PARSE', st, owner_epoch=ep, owner_session='ses-b')
        vref, vauth = make_verifier_receipt(
            self.tmp, workspace=self.repo_a, project_id='proj-d', task_id='T-PARSE', owner_epoch=ep,
        )
        done = transition_coord_task(
            self.coord, 'proj-d', 'T-PARSE', 'DONE', owner_epoch=ep, owner_session='ses-b',
            verification_ref=vref, authorization=vauth,
        )
        self.assertEqual(done['status'], 'OK')

    def test_mc_d04_d06_event_driven_review_dedup_active_time_and_material_objection_visibility(self):
        # Concurrent heartbeats in same minute bucket are deduplicated; backwards clock jumps ignored!
        ts = [
            '2027-01-01T09:00:00Z', '2027-01-01T09:00:10Z', '2027-01-01T09:00:20Z',  # same bucket
            '2027-01-01T08:55:00Z',  # backwards clock jump!
            '2027-01-01T09:04:00Z',
            '2027-01-01T09:08:00Z',
        ]
        sec = compute_dedup_active_seconds(ts)
        self.assertGreater(sec, 0)
        self.assertLessEqual(sec, 900)

        # Import failure events -> triggers FAILURE review with real 14-agent roles in observe mode
        ev_file = self.repo_a / 'events.jsonl'
        ev_file.write_text('\n'.join([
            json.dumps({'id': 'f1', 'kind': 'failure', 'at': '2027-01-01T09:00:00Z', 'goal_id': 'G1'}),
            json.dumps({'id': 'f2', 'kind': 'failure', 'at': '2027-01-01T09:03:00Z', 'goal_id': 'G1'}),
        ]) + '\n', encoding='utf-8')
        sid = register_source(self.coord, 'proj-d', str(ev_file), 'events', worktree_id=self.pa['worktree_id'])['source']['source_id']
        import_events_jsonl(self.coord, 'proj-d', str(ev_file), source_id=sid)

        ev_res = evaluate_events_for_reviews(
            self.coord, 'proj-d', 'goal:G1', candidate_ref='cand-1', mode='observe',
            now_iso='2027-01-01T09:05:00Z',
        )
        self.assertEqual(ev_res['status'], 'CREATED')
        self.assertEqual(ev_res['trigger_type'], 'FAILURE')
        self.assertEqual(ev_res['mode'], 'observe')
        self.assertIn('challenger', ev_res['recommended_roles'])

        # MC-D06: MATERIAL objection stays visible even if Chief DEFERs it, and bypasses periodic cooldown!
        raise_objection(
            self.coord, 'proj-d', raised_by_role='challenger', raised_by_session='ch-1',
            severity='MATERIAL', claim='Missing edge-case guard', evidence_refs=['ev:e1'],
            impact_refs=['goal:G1'], minimal_check='test edge case', objection_id='obj-mat-d6',
        )
        respond_objection(
            self.coord, 'proj-d', 'obj-mat-d6', disposition='DEFERRED',
            responder_role='chief', responder_session='chief-a', reason='Deferred to next PR',
        )
        open_objs = list_objections(self.coord, 'proj-d', open_only=True)['objections']
        self.assertEqual([o['objection_id'] for o in open_objs], ['obj-mat-d6'])


if __name__ == '__main__':
    unittest.main()
