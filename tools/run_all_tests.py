#!/usr/bin/env python3
"""Run the package's shared offline checks and report each result."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

BASE = Path(__file__).resolve().parents[1]
PYTHON = [sys.executable, '-B']


def check_manifest():
    count = 0
    for line in (BASE / 'SHA256SUMS.txt').read_text(encoding='utf-8').splitlines():
        match = re.fullmatch(r'([0-9a-f]{64}) [ *](.+)', line)
        if not match:
            raise ValueError(f'Malformed checksum on line {count + 1}')
        expected, name = match.groups()
        path = (BASE / name).resolve()
        if not path.is_relative_to(BASE):
            raise ValueError(f'Checksum path outside package: {name}')
        with path.open('rb') as stream:
            actual = hashlib.file_digest(stream, 'sha256').hexdigest()
        if actual != expected:
            raise ValueError(f'{name}: checksum mismatch')
        count += 1
    if not count:
        raise ValueError('Empty checksum manifest')
    return f'{count} files verified'


def offline_suites(with_graphviz=False, with_opencode_e2e=False):
    yield 'package', [*PYTHON, 'tools/validate_package.py']
    yield 'chief-compat', [*PYTHON, 'tools/check_chief_compat.py', '.opencode/agents/chief.md']
    yield 'build-manager-processes', [*PYTHON, 'tests/test_tt_build.py']
    yield 'coord-projection-sqlite', [*PYTHON, 'tests/test_tt_coord.py']
    yield 'coord-r3-governance', [*PYTHON, 'tests/test_tt_coord_r3.py']
    yield 'coord-review-scheduler', [*PYTHON, 'tests/test_tt_coord_review.py']
    yield 'coord-r4-mailbox-mcp', [*PYTHON, 'tests/test_tt_coord_r4.py']
    yield 'coord-r5-context-pack', [*PYTHON, 'tests/test_tt_coord_r5.py']
    yield 'coord-r6-eval-bridge', [*PYTHON, 'tests/test_tt_coord_r6.py']
    yield 'activation-p0', [*PYTHON, 'tests/test_activation.py']
    yield 'storage-manager-p1', [*PYTHON, 'tests/test_storage_manager.py']
    yield 'context-pack-v2-p2', [*PYTHON, 'tests/test_context_pack_v2.py']
    yield 'fork-experiments-p5', [*PYTHON, 'tests/test_tt_coord_experiments.py']
    yield 'tui-commands-swarm-p6p7', [*PYTHON, 'tests/test_tui_commands.py']
    yield 'monitor-batch-a-correctness', [*PYTHON, '-m', 'unittest', 'tests/test_batch_a_correctness.py']
    yield 'monitor-batch-b-identity-events', [*PYTHON, '-m', 'unittest', 'tests/test_batch_b_identity_events.py']
    yield 'monitor-batch-c-panel-mcp', [*PYTHON, '-m', 'unittest', 'tests/test_batch_c_monitor_panel.py']
    yield 'monitor-batch-d-blackboard-reviews', [*PYTHON, '-m', 'unittest', 'tests/test_batch_d_blackboard_reviews.py']
    yield 'monitor-batch-e-context-recovery-storage', [*PYTHON, '-m', 'unittest', 'tests/test_batch_e_context_recovery_storage.py']
    yield 'monitor-batch-f-superhao-adapter', [*PYTHON, '-m', 'unittest', 'tests/test_batch_f_superhao_adapter.py']
    yield 'v15-batch-g-review-bridge', [*PYTHON, '-m', 'unittest', 'tests/test_batch_g_review_bridge.py']
    yield 'v15-batch-h-verified-done-recovery', [*PYTHON, '-m', 'unittest', 'tests/test_batch_h_verified_done_recovery.py']
    yield 'v15-batch-j-monitor-e2e', [*PYTHON, '-m', 'unittest', 'tests/test_batch_j_monitor_e2e.py']
    yield 'v15r-batch-k1-auth-recovery-host', [*PYTHON, '-m', 'unittest', 'tests/test_batch_k1_auth_recovery_host.py']
    yield 'v15r-batch-k2-decisions-intents', [*PYTHON, '-m', 'unittest', 'tests/test_batch_k2_decisions_and_intents.py']
    yield 'v15r-batch-k3-review-mailbox', [*PYTHON, '-m', 'unittest', 'tests/test_batch_k3_review_and_mailbox_chains.py']
    yield 'v16-batch-b-sessions-members', [*PYTHON, '-m', 'unittest', 'tests/test_v16_batch_b_sessions_members.py']
    yield 'v16-batch-c-policy-decisions', [*PYTHON, '-m', 'unittest', 'tests/test_v16_batch_c_policy_and_decisions.py']
    yield 'v16-batch-def-collab-monitor', [*PYTHON, '-m', 'unittest', 'tests/test_v16_batch_def_collab_memory_monitor.py']
    yield 'v161-production-closure', [*PYTHON, '-m', 'unittest', 'tests/test_v161_production_closure.py']
    yield 'v163-batch-b-dispatch-proposals', [*PYTHON, '-m', 'unittest', 'tests/test_v163_batch_b_dispatch_proposals.py']
    yield 'v163-batch-c-proposal-activation', [*PYTHON, '-m', 'unittest', 'tests/test_v163_batch_c_proposal_activation.py']
    yield 'v163-batch-de-evidence-human-monitor', [*PYTHON, '-m', 'unittest', 'tests/test_v163_batch_de_evidence_human_monitor.py']
    yield 'v163-batch-fg-launcher-wezterm', [*PYTHON, '-m', 'unittest', 'tests/test_v163_batch_fg_launcher_wezterm.py']
    yield 'v163-rc2-hardening', [*PYTHON, '-m', 'unittest', 'tests/test_v163_rc2_hardening.py']
    yield 'runtime-guard-python', [*PYTHON, 'tests/test_runtime_guard.py']
    for name in ('test_controller', 'test_v2_adapter', 'test_review_records'):
        yield name, [*PYTHON, '-m', 'unittest', 'discover', '-s', 'tests', '-p', f'{name}.py']
    yield 'skill-eval-cases', [
        *PYTHON, 'tools/skill_eval.py', 'validate', '--cases', 'tests/skill_eval/cases.json']
    yield 'dispatch-cases', [
        *PYTHON, 'tools/skill_eval.py', 'validate', '--cases', 'tests/skill_eval/dispatch.json']
    yield 'skill-eval', [*PYTHON, 'tests/test_skill_eval.py']
    yield 'dispatch-prompt', [*PYTHON, 'tests/test_dispatch_prompt.py']
    yield 'project-verification', [*PYTHON, 'tests/test_project_verification.py']
    yield 'recovery-bridge', [*PYTHON, 'tests/test_recovery_bridge.py']
    yield 'codebase-index', [*PYTHON, 'tests/test_codebase_index.py']
    yield 'context-walk', [*PYTHON, 'tests/test_context_walk.py']
    yield 'domain-glossary', [*PYTHON, 'tests/test_domain_glossary.py']
    yield 'tool-stream-proxy', [*PYTHON, '-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_tool_stream_proxy.py']
    if with_opencode_e2e:
        yield 'opencode-proxy-e2e', [*PYTHON, '-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_opencode_proxy_e2e.py']
    yield 'wiki-scripts', [*PYTHON, '.opencode/skills/llm-wiki-engineering/tests/test_scripts.py']
    if with_graphviz:
        yield 'architecture-navigator', [
            *PYTHON, '.opencode/skills/architecture-navigator/tests/test_architecture.py']
    node = shutil.which('node')
    for script in sorted((BASE / 'tests').glob('test-*.mjs')):
        yield script.stem, [node, str(script.relative_to(BASE))] if node else None
    yield 'manifest', ['sha256sum', '-c', 'SHA256SUMS.txt'] if shutil.which('sha256sum') else []


def run_suite(name, argv):
    try:
        if argv is None:
            raise FileNotFoundError('Node.js is required for this suite')
        if not argv:
            return dict(name=name, command=['python checksum fallback'], exit_code=0,
                        output=check_manifest())
        child = subprocess.run(argv, cwd=BASE, check=False, capture_output=True,
                               text=True, encoding='utf-8', errors='replace')
        lines = (child.stdout + child.stderr).strip().splitlines()
        if name == 'manifest' and child.returncode == 0:
            lines = [f'{len(lines)} files verified']
        return dict(name=name, command=argv, exit_code=child.returncode, output='\n'.join(lines))
    except (OSError, ValueError) as exc:
        return dict(name=name, command=argv, exit_code=1, output=str(exc))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json', action='store_true', help='emit the summary as JSON')
    parser.add_argument('--with-graphviz', action='store_true',
                        help='require the Architecture Navigator suite (needs dot)')
    parser.add_argument('--with-opencode-e2e', action='store_true',
                        help='run real OpenCode CLI loopback proxy E2E suite (requires opencode-cli)')
    parser.add_argument('--cargo-evidence', type=Path,
                        help='run real offline Cargo matrix in a NEW local directory outside projects')
    args = parser.parse_args()
    optional = {'architecture-browser': 'NOT_TESTED: separate Playwright/Chromium check'}
    if not args.with_graphviz:
        optional['architecture-navigator'] = 'NOT_TESTED: use --with-graphviz with dot installed'
    if not args.with_opencode_e2e:
        optional['opencode-proxy-e2e'] = 'NOT_TESTED: use --with-opencode-e2e with opencode-cli installed'
    results = [run_suite(name, argv) for name, argv in offline_suites(args.with_graphviz, args.with_opencode_e2e)]
    if args.cargo_evidence:
        results.append(run_suite('cargo-workstation', [*PYTHON, 'tools/bench_tt_build.py',
                                                       '--output', str(args.cargo_evidence)]))
    else:
        optional['cargo-workstation'] = 'NOT_TESTED: supply --cargo-evidence NEW_LOCAL_DIR'
    passed = sum(result['exit_code'] == 0 for result in results)
    failed = len(results) - passed
    if args.json:
        print(json.dumps(dict(passed=passed, failed=failed, suites=results, optional=optional), ensure_ascii=False, indent=2))
    else:
        for result in results:
            status = 'PASS' if result['exit_code'] == 0 else 'FAIL'
            if result['name'] == 'cargo-workstation' and result['exit_code'] == 2:
                status = 'BLOCKED'
            print(f"{status} {result['name']} (exit {result['exit_code']})")
            if result['output']:
                print(result['output'])
        for name, note in optional.items():
            print(f'{name}: {note}')
        print(f'{passed}/{len(results)} suites PASS, {failed} FAIL')
    return int(failed != 0)


if __name__ == '__main__':
    raise SystemExit(main())
