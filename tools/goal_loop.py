#!/usr/bin/env python3
"""Small Goal Loop prototype. Uses existing OpenCode CLI; does NOT guarantee production isolation."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Minimal OpenCode Builder + external acceptance loop")
    p.add_argument('--workspace', type=Path, required=True, help='Authorised project workspace')
    p.add_argument('--contract', type=Path, required=True, help='JSON contract OUTSIDE workspace')
    p.add_argument('--opencode-bin', default='opencode', help='OpenCode executable (test only: fake executable)')
    p.add_argument('--dry-run', action='store_true', help='Validate contract without executing Builder/Verifier')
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
    logs = workspace/'.thinktank_runs'
    if args.dry_run:
        print('CONTRACT VALID: workspace, protected files and argv shape passed')
        print('Verifier argv:', verify)
        print('Log directory (if run):', logs)
        return 0
    logs.mkdir(exist_ok=True)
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
            if previous_state == 'BLOCKED':
                print('BLOCKED: prior run requires manual resolution; do not auto-resume',file=sys.stderr)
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

    def invariant_ok() -> bool:
        return all(f.is_file() and sha256(f) == digest for file, digest in fingerprints.items() for f in [Path(file)])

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
        prompt = (f'你是已获授权的 Builder。读取工作区的真实代码和相关测试。\n'
                  f'已批准目标（只读）：{goal_file}\n'
                  f'仅修复最近一次失败项，不能更改 Goal、验收程序或预期真值。\n'
                  f'上一轮独立验收失败信息如下：\n{last_failure}\n'
                  f'不要发布、推送或执行未授权的破坏性操作。完成后报告改动与快速测试。')
        try:
            b = subprocess.run([args.opencode_bin, 'run', '--agent', 'builder', prompt],cwd=workspace,
                               text=True,capture_output=True,timeout=timeout,check=False)
            (logs/f'builder_{iteration+1}.log').write_text(
                f'exit={b.returncode}\nSTDOUT:\n{b.stdout}\nSTDERR:\n{b.stderr}',encoding='utf-8')
        except (subprocess.TimeoutExpired, OSError) as e:
            record('BLOCKED', iteration, f'cannot execute OpenCode Builder: {e}')
            return 2
        if not invariant_ok():
            record('BLOCKED', iteration, 'Builder altered protected Goal / verifier assets')
            return 2
        if b.returncode != 0:
            record('BLOCKED', iteration, f'OpenCode Builder exit={b.returncode}; inspect builder log')
            return 2
        record('BUILD_DONE', iteration + 1, 'Builder returned success; independent re-verification still required')
    return 1

if __name__ == '__main__':
    sys.exit(main())
