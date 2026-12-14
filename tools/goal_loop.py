#!/usr/bin/env python3
"""Small Goal Loop prototype. Uses existing OpenCode CLI; does NOT guarantee production isolation."""
from __future__ import annotations
import argparse
import hashlib
import json
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def chief_result(output: str) -> tuple[str, str | None]:
    """Read the V1 CLI JSON events for a decision and one completed Builder."""
    last_text = ''
    builder_id = None
    builder_count = 0
    for line in output.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        part = event.get('part', {})
        if event.get('type') == 'error':
            raise ValueError('OpenCode reported a session error')
        if event.get('type') == 'text':
            last_text = part.get('text', '').strip()
        if event.get('type') != 'tool_use' or part.get('tool') != 'task':
            continue
        state = part.get('state', {})
        inputs = state.get('input', {})
        if inputs.get('subagent_type') != 'builder':
            continue
        builder_count += 1
        metadata = state.get('metadata', {})
        session_id = metadata.get('sessionId')
        if (state.get('status') != 'completed' or inputs.get('background')
                or metadata.get('background') or not isinstance(session_id, str)
                or not session_id.startswith('ses_') or not session_id.removeprefix('ses_').isalnum()):
            raise ValueError('no completed foreground Builder session')
        builder_id = session_id
    marker = last_text.splitlines()[-1].strip() if last_text else ''
    if marker not in {'LOOP_DECISION: REVERIFY', 'LOOP_DECISION: RETHINK', 'LOOP_DECISION: BLOCKED'}:
        raise ValueError('Chief did not return a supported decision marker')
    decision = marker.removeprefix('LOOP_DECISION: ')
    if builder_count > 1 or (decision == 'REVERIFY' and builder_count != 1):
        raise ValueError('REVERIFY requires exactly one completed Builder task')
    return decision, builder_id


def verify_once(workspace: Path, logs: Path, verify: list[str], timeout: int, invariant_ok) -> int:
    """Store one external acceptance result for the interactive Chief."""
    log_path = logs/'verify_manual.log'
    with log_path.open('a', encoding='utf-8') as log:
        log.write(f'\n[{now()}] $ {shlex.join(verify)}\n')
        if not invariant_ok():
            log.write('BLOCKED: protected inputs changed before verification\n')
            print(f'BLOCKED: protected inputs changed; see {log_path}')
            return 2
        log.flush()
        try:
            result = subprocess.run(verify, cwd=workspace, stdout=log, stderr=subprocess.STDOUT,
                                    timeout=timeout, check=False)
        except (subprocess.TimeoutExpired, OSError) as exc:
            log.write(f'\nBLOCKED: {exc}\n')
            print(f'BLOCKED: verifier did not complete; see {log_path}')
            return 2
        log.write(f'\nexit={result.returncode}\n')
        if not invariant_ok():
            log.write('BLOCKED: protected inputs changed during verification\n')
            print(f'BLOCKED: protected inputs changed; see {log_path}')
            return 2
        outcome = {0: 'PASS (external checks)', 1: 'FAIL (return evidence to Chief)'}.get(result.returncode, 'BLOCKED')
        print(f'{outcome}: {log_path}')
        return result.returncode if result.returncode in (0, 1) else 2


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="External acceptance for the interactive OpenCode Chief")
    p.add_argument('--workspace', type=Path, required=True, help='Authorised project workspace')
    p.add_argument('--contract', type=Path, required=True, help='JSON contract OUTSIDE workspace')
    p.add_argument('--opencode-bin', default='opencode', help='OpenCode executable (test only: fake executable)')
    p.add_argument('--dry-run', action='store_true', help='Validate contract without executing Builder/Verifier')
    p.add_argument('--legacy-v1-loop', action='store_true',
                   help='Opt into the legacy V1 foreground Task loop with compatible V1 Agent files')
    args = p.parse_args(argv)
    workspace = args.workspace.resolve()
    contract_file = args.contract.resolve()
    if not workspace.is_dir():
        p.error('workspace does not exist')
    if not contract_file.is_file():
        p.error('contract file does not exist')
    try:
        cfg = json.loads(contract_file.read_text(encoding='utf-8'))
        if cfg.get('status') != 'APPROVED':
            raise ValueError('contract status must be APPROVED by user')
        goal_file = Path(cfg['goal_file']).resolve()
        verify = cfg['verify']
        if not isinstance(verify, list) or not verify or not all(isinstance(x, str) for x in verify):
            raise ValueError('verify must be a nonempty argv array, not a shell string')
        files = [contract_file, goal_file] + [Path(x).resolve() for x in cfg.get('verify_assets', [])]
        if len(set(files)) != len(files):
            files = list(dict.fromkeys(files))
        for path in files:
            if not path.is_file():
                raise ValueError(f'protected input does not exist: {path}')
            if path.is_relative_to(workspace):
                raise ValueError(f'protected input must be OUTSIDE Builder workspace: {path}')
        max_rounds = int(cfg.get('max_rounds', 5))
        timeout = int(cfg.get('timeout_seconds', 900))
        if not 1 <= max_rounds <= 30 or not 1 <= timeout <= 7200:
            raise ValueError('max_rounds 1..30, timeout_seconds 1..7200')
    except (ValueError, TypeError, KeyError, OSError, json.JSONDecodeError) as e:
        print(f'Invalid contract: {e}', file=sys.stderr)
        return 2

    fingerprints = {str(f): sha256(f) for f in files}
    def invariant_ok() -> bool:
        return all(f.is_file() and sha256(f) == digest for file, digest in fingerprints.items() for f in [Path(file)])

    logs = workspace/'.thinktank_runs'
    if args.dry_run:
        print('CONTRACT VALID: workspace, protected files and argv shape passed')
        print('Verifier argv:', verify)
        print('Log directory (if run):', logs)
        return 0
    logs.mkdir(exist_ok=True)
    if not args.legacy_v1_loop:
        return verify_once(workspace, logs, verify, timeout, invariant_ok)
    status_path = logs/'status.json'
    events = logs/'events.ndjson'
    start_iteration = 0
    if status_path.exists():
        try:
            previous = json.loads(status_path.read_text(encoding='utf-8'))
            if previous.get('protected_sha256') != fingerprints:
                print('BLOCKED: protected contract/Goal/verify files differ from prior run; use a new workspace or explicitly archive the old run',file=sys.stderr)
                return 2
            previous_state = previous.get('state')
            if previous_state == 'LIMIT':
                print('LIMIT: prior run exhausted the agreed rounds; manually review before restarting',file=sys.stderr)
                return 1
            if previous_state in {'BLOCKED', 'RETHINK', 'CHIEF_RUNNING'}:
                print(f'{previous_state}: prior run requires manual resolution; do not auto-resume',file=sys.stderr)
                return 2
            start_iteration = int(previous['iteration'])
            if not 0 <= start_iteration <= max_rounds:
                raise ValueError('invalid saved iteration')
            print(f'Resume from verification round {start_iteration} (previous={previous_state})')
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as e:
            print(f'BLOCKED: invalid state file: {e}',file=sys.stderr)
            return 2

    def record(state: str, iteration: int, detail: str):
        item = {'timestamp': now(), 'state': state, 'iteration': iteration, 'detail': detail, 'protected_sha256': fingerprints}
        with events.open('a', encoding='utf-8') as f:
            f.write(json.dumps(item, ensure_ascii=False)+'\n')
        status_path.write_text(json.dumps(item, indent=2, ensure_ascii=False)+'\n', encoding='utf-8')
        print(f"[{iteration}] {state}: {detail}")

    last_failure = ''
    for iteration in range(start_iteration, max_rounds + 1):
        if not invariant_ok():
            record('BLOCKED', iteration, 'protected Goal / verifier inputs changed; stop and review')
            return 2
        try:
            v = subprocess.run(verify, cwd=workspace, text=True, capture_output=True, timeout=timeout, check=False)
            (logs/f'verify_{iteration}.log').write_text(f'$ {shlex.join(verify)}\nexit={v.returncode}\n\nSTDOUT:\n{v.stdout}\nSTDERR:\n{v.stderr}',encoding='utf-8')
        except (subprocess.TimeoutExpired, OSError) as e:
            record('BLOCKED', iteration, f'cannot execute verifier: {e}')
            return 2
        if not invariant_ok():
            record('BLOCKED', iteration, 'protected assets changed during verifier')
            return 2
        if v.returncode == 0:
            record('PASS', iteration, 'external verification exit=0; check user-only AC separately')
            return 0
        if v.returncode != 1:
            record('BLOCKED', iteration, f'verifier exit={v.returncode}; inspect evidence file')
            return 2
        last_failure = (v.stdout + '\n' + v.stderr)[-12000:]
        record('FAIL', iteration, 'verified failure; inspect verify_N.log')
        if iteration == max_rounds:
            record('LIMIT', iteration, f'max_rounds={max_rounds}; remaining acceptance failure')
            return 1
        prompt = (f'你是 Chief。已批准 Goal（只读）：{goal_file}\n'
                  '本轮只调度，所有实现写入只能交给 Builder。遵守 Goal 的授权范围。\n'
                  '将下面的独立验收输出当作证据。先判断失败类型，必要时同批前台委派互相独立的只读诊断并汇合。'
                  '结论明确为实现问题时，使用 Task 前台委派一次 Builder，并等待真实完成。\n'
                  '禁止更改 Goal、验收程序或真值。禁止发布、推送及未授权操作。'
                  '外部脚本负责复验，无需调用 Verifier 重跑。\n'
                  '返回简短理由和证据，并在最后一行单独写 LOOP_DECISION: REVERIFY'
                  '（Builder 已完成），LOOP_DECISION: RETHINK（目标、模型或验收定义需重审），'
                  '或 LOOP_DECISION: BLOCKED（权限、环境、关键证据或委派缺失）。\n'
                  f'上一轮独立验收输出：\n{last_failure}')
        record('CHIEF_RUNNING', iteration, 'delegating diagnosis and bounded repair')
        try:
            b = subprocess.run([args.opencode_bin, 'run', '--agent', 'chief', '--format', 'json', prompt],cwd=workspace,
                               text=True,capture_output=True,timeout=timeout,check=False)
            (logs/f'chief_{iteration+1}.log').write_text(
                f'exit={b.returncode}\nSTDOUT:\n{b.stdout}\nSTDERR:\n{b.stderr}',encoding='utf-8')
        except (subprocess.TimeoutExpired, OSError) as e:
            record('BLOCKED', iteration, f'OpenCode Chief failed: {type(e).__name__}; inspect workspace and session')
            return 2
        if not invariant_ok():
            record('BLOCKED', iteration, 'Builder altered protected Goal / verifier assets')
            return 2
        if b.returncode != 0 or 'falling back to default agent' in (b.stdout + b.stderr).lower():
            record('BLOCKED', iteration, f'OpenCode Chief exit={b.returncode} or agent fallback; inspect chief log')
            return 2
        try:
            decision, builder_id = chief_result(b.stdout)
        except (AttributeError, TypeError, ValueError) as e:
            record('BLOCKED', iteration, f'invalid Chief dispatch evidence: {e}; inspect chief log')
            return 2
        if decision != 'REVERIFY':
            record(decision, iteration, 'Chief stopped this round; inspect chief log')
            return 2
        record('BUILD_DONE', iteration + 1, f'Builder session {builder_id} completed; independent re-verification required')
    return 1

if __name__ == '__main__':
    sys.exit(main())
