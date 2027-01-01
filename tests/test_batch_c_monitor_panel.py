"""Batch C Monitor Chief, Deterministic Panel Snapshot, Watch Loop & MCP Read-Only Tests (MC-C01..C08)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS = REPO_ROOT / 'tools'
TT = TOOLS / 'tt'
sys.path.insert(0, str(TOOLS))

from tt_coord.importer import import_events_jsonl  # noqa: E402
from tt_coord.mailbox import raise_objection, send_message  # noqa: E402
from tt_coord.mcp_server import _tool_defs, dispatch_tool  # noqa: E402
from tt_coord.store import connect, init_db, register_agent, register_project, register_source  # noqa: E402
from tt_coord.tui_view import (  # noqa: E402
    build_panel_snapshot,
    render_panel_markdown,
    render_panel_text,
    run_panel_watch,
)


def _init_repo(p: Path):
    p.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q'], cwd=p, check=True)
    subprocess.run(['git', 'config', 'user.email', 't@e.c'], cwd=p, check=True)
    subprocess.run(['git', 'config', 'user.name', 'T'], cwd=p, check=True)
    (p / 'README.md').write_text('# repo\n', encoding='utf-8')
    subprocess.run(['git', 'add', '.'], cwd=p, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'init'], cwd=p, check=True)


class TestBatchCMonitorPanel(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.coord.mkdir(mode=0o700)
        init_db(self.coord)
        self.repo = self.tmp / 'repo'
        _init_repo(self.repo)
        self.proj = register_project(self.coord, str(self.repo), project_id='proj-mon')
        for idx in range(1, 5):
            register_agent(self.coord, 'proj-mon', f'chief-{idx}', 'chief', mode='execution')
        register_agent(self.coord, 'proj-mon', 'chief-mon-1', 'chief', mode='monitor')
        register_agent(self.coord, 'proj-mon', 'chief-mon-2', 'chief', mode='monitor')

    def tearDown(self):
        self._td.cleanup()

    def test_mc_c01_c02_monitor_mcp_strict_readonly_enforcement(self):
        mon_tools = {t['name'] for t in _tool_defs(mode='monitor')}
        self.assertIn('coord_panel_snapshot', mon_tools)
        self.assertIn('coord_blackboard_list', mon_tools)
        self.assertIn('coord_conflicts', mon_tools)
        for forbidden in ('coord_send', 'coord_ack', 'coord_objection_raise', 'coord_objection_respond', 'coord_review_request'):
            self.assertNotIn(forbidden, mon_tools)
            with self.assertRaises(PermissionError) as ctx:
                dispatch_tool(self.coord, 'proj-mon', 'chief-mon-1', 'chief', forbidden, {}, mode='monitor')
            self.assertIn('MONITOR_READONLY_VIOLATION', str(ctx.exception))

        # Stdio MCP in monitor mode rejects direct invocation of coord_send even if model bypasses tools/list
        reqs = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list', 'params': {}},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'coord_panel_snapshot', 'arguments': {}}},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {
                'name': 'coord_send', 'arguments': {'recipients': ['chief-1'], 'kind': 'INFO', 'subject': 'x', 'body': 'y'},
            }},
        ]
        env = dict(os.environ, TT_COORD_HOME=str(self.coord))
        p = subprocess.run(
            [sys.executable, '-B', str(TT), 'coord', 'mcp',
             '--project', 'proj-mon', '--actor', 'chief-mon-1', '--role', 'chief', '--mode', 'monitor'],
            input='\n'.join(json.dumps(r) for r in reqs) + '\n',
            capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        resps = {json.loads(ln)['id']: json.loads(ln) for ln in p.stdout.strip().splitlines()}
        self.assertFalse(resps[2]['result']['isError'])
        snap = json.loads(resps[2]['result']['content'][0]['text'])
        self.assertEqual(snap['project_id'], 'proj-mon')
        self.assertEqual(snap['coverage']['registered_chiefs'], 4)
        self.assertEqual(snap['coverage']['monitor_observers'], 2)
        self.assertTrue(resps[3]['result']['isError'])
        self.assertIn('MONITOR_READONLY_VIOLATION', resps[3]['result']['content'][0]['text'])

    def test_mc_c03_c04_exact_blocking_count_across_105_objections_and_readonly_snapshot(self):
        # Seed 2 severe objections FIRST, then 105 newer MINOR objections so pagination would hide severe if naive!
        raise_objection(
            self.coord, 'proj-mon', raised_by_role='challenger', raised_by_session='ch-1',
            severity='BLOCKING', claim='Critical safety violation', evidence_refs=['ev:crit1'],
            impact_refs=['task:T1'], minimal_check='verify', objection_id='obj-block-1',
        )
        raise_objection(
            self.coord, 'proj-mon', raised_by_role='system-architect', raised_by_session='arch-1',
            severity='MATERIAL', claim='Contract drift', evidence_refs=['ev:mat1'],
            impact_refs=['task:T1'], minimal_check='verify', objection_id='obj-mat-1',
        )
        for i in range(105):
            raise_objection(
                self.coord, 'proj-mon', raised_by_role='builder', raised_by_session='b-1',
                severity='MINOR', claim=f'Minor lint {i}', evidence_refs=[f'ev:{i}'],
                impact_refs=['task:T1'], minimal_check='lint', objection_id=f'obj-minor-{i:03d}',
            )
        send_message(
            self.coord, 'proj-mon', sender_instance='chief-1', sender_role='chief',
            recipients=['chief-2'], kind='PROPOSAL', subject='Interface RFC', body={'v': 1},
        )

        # Snapshot with tiny limit=5 MUST still report exact 2 severe + 107 total and NEVER return OK!
        con = connect(self.coord, readonly=True)
        before_packs = con.execute('SELECT COUNT(*) FROM context_packs').fetchone()[0]
        before_acked = con.execute("SELECT COUNT(*) FROM mailbox_recipients WHERE delivery_status='ACKED'").fetchone()[0]
        con.close()

        snap = build_panel_snapshot(self.coord, 'proj-mon', limit=5)
        self.assertEqual(snap['status'], 'ATTENTION_REQUIRED')
        self.assertEqual(snap['views']['review']['open_material_objections'], 2)
        self.assertEqual(snap['views']['memory']['blocking_objections_count'], 2)
        self.assertEqual(snap['views']['memory']['open_objections_count'], 107)
        self.assertTrue(snap['views']['review']['truncated'])
        # Top 2 items pinned by severity!
        top_sevs = [o['severity'] for o in snap['views']['review']['open_objections'][:2]]
        self.assertEqual(top_sevs, ['BLOCKING', 'MATERIAL'])

        # Same source via Markdown & Text rendering
        md = render_panel_markdown(snap)
        txt = render_panel_text(snap)
        self.assertIn('ATTENTION_REQUIRED', md)
        self.assertIn('Open Material/Blocking Objections (Exact)**: `2`', md)
        self.assertIn('open_material_exact=2', txt)

        # Strictly read-only: zero writes to context_packs or mailbox ACKs
        con = connect(self.coord, readonly=True)
        after_packs = con.execute('SELECT COUNT(*) FROM context_packs').fetchone()[0]
        after_acked = con.execute("SELECT COUNT(*) FROM mailbox_recipients WHERE delivery_status='ACKED'").fetchone()[0]
        con.close()
        self.assertEqual(before_packs, after_packs)
        self.assertEqual(before_acked, after_acked)

    def test_mc_c06_c07_c08_watch_backoff_reset_required_and_tui_shim(self):
        ev_file = self.repo / 'events.jsonl'
        ev_file.write_text(
            '\n'.join([
                json.dumps({'id': 'ev-c1', 'kind': 'loaded', 'session': 'ses-1'}),
                json.dumps({'id': 'ev-c2', 'kind': 'host_event', 'session': 'ses-1'}),
            ]) + '\n',
            encoding='utf-8',
        )
        sid = register_source(self.coord, 'proj-mon', str(ev_file), 'events', worktree_id=self.proj['worktree_id'])['source']['source_id']
        import_events_jsonl(self.coord, 'proj-mon', str(ev_file), source_id=sid)

        # MC-C07: Bounded watch loop advances cursor & backs off on idle with 0 LLM calls
        slept = []
        outs = run_panel_watch(
            self.coord, 'proj-mon', interval=2.0, max_ticks=3, fmt='json',
            sleep_fn=lambda s: slept.append(s),
        )
        self.assertEqual(len(outs), 3)
        snaps = [json.loads(o) for o in outs]
        self.assertEqual(snaps[0]['render']['llm_calls'], 0)
        self.assertEqual(snaps[0]['render']['mode'], 'cli_watch')
        self.assertEqual(slept[0], 2.0)
        self.assertGreater(slept[1], 2.0)  # idle backoff!

        # MC-C08: Pruned history triggers reset_required & DEGRADED in panel snapshot
        con = connect(self.coord, readonly=False)
        try:
            con.execute('DELETE FROM event_projection WHERE seq=1')
        finally:
            con.close()
        # Querying from pruned cursor=0 doesn't reset, but cursor=1 when min_seq=3 would reset; insert seq 3 & delete seq 2
        ev_file.write_text(ev_file.read_text(encoding='utf-8') + json.dumps({'id': 'ev-c3', 'kind': 'host_event', 'session': 'ses-1'}) + '\n', encoding='utf-8')
        import_events_jsonl(self.coord, 'proj-mon', str(ev_file), source_id=sid)
        con = connect(self.coord, readonly=False)
        try:
            con.execute('DELETE FROM event_projection WHERE seq <= 2')
        finally:
            con.close()
        snap_rst = build_panel_snapshot(self.coord, 'proj-mon', cursor=1)
        self.assertTrue(snap_rst['views']['events']['reset_required'])
        self.assertEqual(snap_rst['status'], 'DEGRADED')

        # MC-C06: TUI shim probe, fallback honesty, and reload deduplication via Node
        js = f"""
import assert from 'node:assert/strict';
import {{setupThinkTankTui}} from {json.dumps(str(REPO_ROOT / '.opencode/plugins/thinktank-runtime/tui.mjs'))};
const noTui = await setupThinkTankTui({{}}, {{coordHome: {json.dumps(str(self.coord))}, projectId: 'proj-mon'}});
assert.equal(noTui.embedded, false);
assert.equal(noTui.refreshMode, 'CLI_WATCH');
assert.ok(noTui.fallbackReason.includes('host_lacks'));

let disposedCount = 0;
const ctx = {{
  tui: {{
    registerPanel: async () => ({{dispose: async () => {{ disposedCount += 1; }}}}),
    registerCommand: async () => ({{dispose: async () => {{ disposedCount += 1; }}}}),
  }},
}};
const c1 = await setupThinkTankTui(ctx, {{coordHome: {json.dumps(str(self.coord))}, projectId: 'proj-mon'}});
assert.equal(c1.embedded, true);
assert.equal(c1.refreshMode, 'EMBEDDED_TUI');
// Reload on same ctx MUST dispose prior registrations cleanly (no duplicate listeners!)
const c2 = await setupThinkTankTui(ctx, {{coordHome: {json.dumps(str(self.coord))}, projectId: 'proj-mon'}});
assert.equal(disposedCount, 2);
await c2.dispose();
assert.equal(disposedCount, 4);
"""
        p = subprocess.run(['node', '--input-type=module', '-e', js], capture_output=True, text=True, timeout=15)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)


if __name__ == '__main__':
    unittest.main()
