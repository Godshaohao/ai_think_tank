"""Fail-closed Goal Loop V2 controller: single entry for verify, run, status, and resume.

No V1 CLI fallback or legacy loop is retained. All execution modes share one
Goal Contract schema, SHA-256 tamper protection, atomic state persistence, and
independent external verification pipeline.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .deliberation import (
    REQUIRED_ROLES, candidate_fingerprint, canonical_digest, matches,
    review_causes, status_summary, valid_completion,
)

TERMINAL = {
    'PASS',
    'FAIL',
    'RETHINK',
    'STALLED',
    'REPLAN_REQUIRED',
    'USER_REVIEW',
    'BUDGET_LIMIT',
    'BLOCKED',
}
AMBIGUOUS = {'VERIFYING', 'EVALUATED', 'REWORK', 'DISPATCHING', 'WAITING', 'CHECKPOINT', 'RECOVERING'}


def digest(p: Path) -> str:
    with open(p, 'rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def atomic(p: Path, data: dict) -> None:
    t = p.with_name(p.name + '.' + uuid.uuid4().hex)
    with t.open('x', encoding='utf-8') as f:
        os.chmod(t, 0o600)
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    os.replace(t, p)
    fd = os.open(p.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def load_contract(path: Path, root: Path) -> tuple[dict, dict[str, str]]:
    c = json.loads(path.read_text(encoding='utf-8'))
    assert c.get('status') == 'APPROVED', 'contract status must be APPROVED'
    assert isinstance(c.get('goal_id'), str) and c['goal_id'], 'goal_id must be non-empty string'
    assert type(c.get('version')) is int and c['version'] > 0, 'version must be positive int'
    ac = c.get('acceptance')
    assert isinstance(ac, list) and ac and len({a['id'] for a in ac}) == len(ac), 'acceptance must have unique IDs'
    for a in ac:
        assert isinstance(a.get('required'), bool) and a.get('kind') in ('command', 'human'), f"invalid AC: {a}"
        if a['kind'] == 'command':
            argv = a.get('argv')
            assert isinstance(argv, list) and argv and all(isinstance(x, str) and x for x in argv), f"invalid argv: {a}"
    assert any(a['required'] for a in ac), 'at least one required AC is mandatory'
    budget = c.get('budget', {})
    for k in ('max_rounds', 'max_seconds', 'max_recorded_input', 'stall_rounds', 'verify_timeout'):
        assert type(budget.get(k)) is int and budget[k] > 0, f"invalid budget.{k}"
    if 'max_recoveries' in budget:
        assert type(budget['max_recoveries']) is int and budget['max_recoveries'] > 0, 'invalid budget.max_recoveries'
    assert c.get('review_mode', 'observe') in ('observe', 'enforce'), 'invalid review_mode'
    task = c.get('task_contract')
    if task is not None:
        assert isinstance(task, dict), 'invalid task_contract'
        assert isinstance(task.get('task_id'), str) and re.fullmatch(
            r'[A-Za-z0-9_-]{1,80}', task['task_id']
        ), 'invalid task_contract.task_id'
        assert task.get('owner_role') == 'builder', 'Goal implementation owner must be Builder'
        assert task.get('owner_session') is None, 'host determines task_contract.owner_session'
        assert type(task.get('plan_version')) is int and task['plan_version'] > 0, 'invalid task plan'
    verify_assets = c.get('verify_assets', [])
    assert isinstance(verify_assets, list), 'verify_assets must be a list'
    files = [path, Path(c['goal_file']), *[Path(x) for x in verify_assets]]
    assert all(
        p.is_absolute() and p.is_file() and not p.resolve().is_relative_to(root)
        for p in files
    ), 'contract, goal_file, and verify_assets must be existing absolute files outside workspace'
    return c, {str(p.resolve()): digest(p) for p in files}


def read_task_guard_summary(root: Path, goal_id: str | None = None) -> dict | None:
    """Read-only inspection of .thinktank/runtime-v2/task-guard.json if present."""
    ledger_path = root / '.thinktank' / 'runtime-v2' / 'task-guard.json'
    if not ledger_path.exists():
        return None
    try:
        st = ledger_path.lstat()
        if not ledger_path.is_file() or ledger_path.is_symlink() or st.st_uid != os.getuid() or (st.st_mode & 0o077):
            return {'status': 'STATE_UNAVAILABLE', 'reason': 'unsafe_ledger'}
        raw = json.loads(ledger_path.read_text(encoding='utf-8'))
    except Exception as exc:
        return {'status': 'STATE_UNAVAILABLE', 'reason': str(exc)[:200]}
    tasks = raw.get('tasks', {})
    policy_path = Path(__file__).resolve().parents[2] / '.opencode' / 'plugins' / 'thinktank-runtime' / 'policy.json'
    stop_after = 3
    if policy_path.is_file():
        try:
            stop_after = int(json.loads(policy_path.read_text(encoding='utf-8'))['task_guard']['stop_after'])
        except Exception:
            stop_after = 3
    paused_tasks = []
    relevant = {}
    for tid, t in tasks.items():
        if goal_id and t.get('goal_id') not in (goal_id, None):
            continue
        rej = int(t.get('rejections', 0))
        entry = {
            'goal_id': t.get('goal_id'),
            'agent': t.get('agent'),
            'owner_role': t.get('owner_role'),
            'owner_session': t.get('owner_session'),
            'owner_sessions': t.get('owner_sessions', []),
            'plan_version': t.get('plan_version'),
            'plan': t.get('plan', 1),
            'rejections': rej,
            'total_rejections': t.get('total_rejections', rej),
            'paused': rej >= stop_after,
            'progress': t.get('progress', 0),
        }
        relevant[tid] = entry
        if entry['paused']:
            paused_tasks.append(tid)
    return {
        'status': 'REPLAN_REQUIRED' if paused_tasks else 'OK',
        'stop_after': stop_after,
        'paused_tasks': sorted(paused_tasks),
        'tasks': relevant,
    }


def _eval_acceptance(
    root: Path,
    contract: dict,
    fp: dict[str, str],
    evidence_dir: Path,
    log_prefix: str,
) -> tuple[dict[str, str], list[str], str | None]:
    """Run all AC checks with pre/post tamper checks and timeout isolation."""
    def intact() -> bool:
        return all(Path(p).is_file() and digest(Path(p)) == h for p, h in fp.items())

    result: dict[str, str] = {}
    logs: list[str] = []
    timeout = contract['budget']['verify_timeout']
    for idx, a in enumerate(contract['acceptance']):
        if not intact():
            return result, logs, 'protected input changed before AC'
        if a['kind'] == 'human':
            result[a['id']] = 'PENDING'
            continue
        log_path = evidence_dir / f'{log_prefix}-{idx}.log'
        try:
            with log_path.open('xb') as f:
                proc = subprocess.run(
                    a['argv'],
                    cwd=root,
                    stdout=f,
                    stderr=subprocess.STDOUT,
                    timeout=timeout,
                    check=False,
                )
            logs.append(str(log_path))
            result[a['id']] = {0: 'PASS', 1: 'FAIL'}.get(proc.returncode, 'BLOCKED')
        except subprocess.TimeoutExpired:
            logs.append(str(log_path))
            result[a['id']] = 'BLOCKED'
            return result, logs, f"AC {a['id']} timed out after {timeout}s"
        except OSError as exc:
            result[a['id']] = 'BLOCKED'
            return result, logs, f"AC {a['id']} execution failed: {exc}"
    if not intact():
        return result, logs, 'protected input changed during AC'
    return result, logs, None


def verify_once(workspace: str | Path, contract_path: str | Path) -> dict:
    """Run a single independent external verification without any model or adapter."""
    if not __debug__:
        raise RuntimeError('optimized Python unsupported')
    root = Path(workspace).resolve()
    cpath = Path(contract_path).resolve()
    contract, fp = load_contract(cpath, root)
    rt_dir = root / '.thinktank' / 'goal-runtime'
    rt_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_path = rt_dir / 'state.json'
    verify_path = rt_dir / 'last_verify.json'
    events_path = rt_dir / 'events.jsonl'

    with (rt_dir / 'lock').open('a', encoding='utf-8') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        seq = 1
        if verify_path.exists():
            try:
                seq = int(json.loads(verify_path.read_text(encoding='utf-8')).get('seq', 0)) + 1
            except Exception:
                seq = 1
        started = time.time()
        result, logs, err = _eval_acceptance(root, contract, fp, rt_dir, f'verify-manual-{seq}')
        required = {a['id']: result.get(a['id'], 'BLOCKED') for a in contract['acceptance'] if a['required']}
        if err or 'BLOCKED' in required.values():
            outcome = 'BLOCKED'
            reason = err or 'verifier error'
        elif all(v == 'PASS' for v in required.values()):
            outcome = 'PASS'
            reason = 'all required external AC passed'
        elif 'FAIL' in required.values():
            outcome = 'FAIL'
            reason = 'required AC failed; return evidence to Chief'
        else:
            outcome = 'USER_REVIEW'
            reason = 'human AC pending'

        record = {
            'mode': 'verify',
            'seq': seq,
            'goal_id': contract['goal_id'],
            'version': contract['version'],
            'phase': outcome,
            'functional_status': outcome,
            'verification': result,
            'required': required,
            'logs': logs,
            'reason': reason,
            'fingerprints': fp,
            'at': time.time(),
            'elapsed_seconds': round(time.time() - started, 4),
        }
        atomic(verify_path, record)
        with events_path.open('a', encoding='utf-8') as ef:
            ef.write(json.dumps({
                'at': record['at'],
                'mode': 'verify',
                'seq': seq,
                'phase': outcome,
                'verification': result,
                'reason': reason,
            }, ensure_ascii=False) + '\n')
        # Do not overwrite an active or ambiguous multi-round run state.json
        if not state_path.exists():
            atomic(state_path, {
                'goal_id': contract['goal_id'],
                'version': contract['version'],
                'mode': 'verify',
                'phase': outcome,
                'round': 0,
                'functional_status': outcome,
                'budget_status': 'NOT_APPLICABLE',
                'verification': result,
                'previous': required,
                'fingerprints': fp,
                'sessions': [],
                'chief': None,
                'stall': 0,
                'reason': reason,
                'last_verify': record,
            })
        return record


def get_status(workspace: str | Path, contract_path: str | Path | None = None) -> dict:
    """Read-only status inspection of Goal Loop V2 runtime and Task Guard ledger."""
    root = Path(workspace).resolve()
    rt_dir = root / '.thinktank' / 'goal-runtime'
    state_path = rt_dir / 'state.json'
    verify_path = rt_dir / 'last_verify.json'
    events_path = rt_dir / 'events.jsonl'

    state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.is_file() else None
    last_verify = json.loads(verify_path.read_text(encoding='utf-8')) if verify_path.is_file() else None
    event_count = len(events_path.read_text(encoding='utf-8').splitlines()) if events_path.is_file() else 0

    goal_id = state.get('goal_id') if state else (last_verify.get('goal_id') if last_verify else None)
    contract_check = None
    if contract_path:
        try:
            c, fp = load_contract(Path(contract_path).resolve(), root)
            goal_id = goal_id or c['goal_id']
            matches = (state.get('fingerprints') == fp) if state and 'fingerprints' in state else None
            contract_check = {'valid': True, 'goal_id': c['goal_id'], 'version': c['version'], 'matches_state': matches}
        except Exception as exc:
            contract_check = {'valid': False, 'error': str(exc)}

    tg = read_task_guard_summary(root, goal_id=goal_id)
    if state is None and last_verify is None:
        return {
            'workspace': str(root),
            'phase': 'NOT_INITIALIZED',
            'event_count': event_count,
            'contract_check': contract_check,
            'task_guard': tg,
        }
    return {
        'workspace': str(root),
        'goal_id': goal_id,
        'version': state.get('version') if state else last_verify.get('version'),
        'phase': state.get('phase') if state else last_verify.get('phase'),
        'round': state.get('round', 0) if state else 0,
        'functional_status': state.get('functional_status') if state else last_verify.get('functional_status'),
        'budget_status': state.get('budget_status') if state else 'NOT_APPLICABLE',
        'recorded_input': state.get('recorded_input') if state else None,
        'elapsed_seconds': state.get('elapsed_seconds') if state else last_verify.get('elapsed_seconds'),
        'verification': state.get('verification') if state else last_verify.get('verification'),
        'chief': state.get('chief') if state else None,
        'sessions': state.get('sessions', []) if state else [],
        'stall': state.get('stall', 0) if state else 0,
        'recoveries': state.get('recoveries', 0) if state else 0,
        'pending_round': state.get('pending_round') if state else None,
        'owned_task': (state.get('receipt') or {}).get('task_contract') if state else None,
        'regression': state.get('regression', False) if state else False,
        'review': status_summary(state or {}),
        'review_due': state.get('review_due') if state else None,
        'reason': state.get('reason') if state else last_verify.get('reason'),
        'event_count': event_count,
        'contract_check': contract_check,
        'last_verify': last_verify,
        'task_guard': tg,
    }


class Controller:
    def __init__(self, root: str | Path, contract: str | Path, adapter):
        if not __debug__:
            raise RuntimeError('optimized Python unsupported')
        self.root = Path(root).resolve()
        self.c, self.fp = load_contract(Path(contract).resolve(), self.root)
        self.a = adapter
        self.dir = self.root / '.thinktank' / 'goal-runtime'
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.dir / 'state.json'
        self.s: dict = {}

    def save(self, phase: str, **kw) -> None:
        self.s.update(kw, phase=phase)
        atomic(self.path, self.s)
        ev = {
            'at': time.time(),
            'phase': phase,
            'round': self.s.get('round', 0),
            'goal_id': self.c['goal_id'],
        }
        if 'reason' in kw and kw['reason']:
            ev['reason'] = str(kw['reason'])[:256]
        if 'recoveries' in self.s:
            ev['recoveries'] = self.s['recoveries']
        if 'review_due' in kw and kw['review_due']['triggers']:
            ev['review_due'] = kw['review_due']
        if 'review' in kw and kw['review']:
            info = status_summary(self.s)
            ev['review'] = {key: info[key] for key in (
                'review_id', 'status', 'triggers', 'disposition', 'minutes_status'
            ) if key in info}
        with (self.dir / 'events.jsonl').open('a', encoding='utf-8') as f:
            f.write(json.dumps(ev, ensure_ascii=False) + '\n')

    def intact(self) -> bool:
        return all(Path(p).is_file() and digest(Path(p)) == h for p, h in self.fp.items())

    def verify(self) -> dict[str, str]:
        seq = int(self.s.get('verify_seq', 0)) + 1
        self.s['verify_seq'] = seq
        result, logs, err = _eval_acceptance(
            self.root, self.c, self.fp, self.dir, f"verify-{self.s['round']}-s{seq}"
        )
        self.s['verify_logs'] = logs
        if err:
            if 'protected input changed' in err:
                raise RuntimeError(err)
            self.s['verify_error'] = err
        return result

    def _task_guard_paused(self, task_id: str | None = None) -> list[str]:
        """Check whether any active task for this goal is paused in Task Guard."""
        summary = read_task_guard_summary(self.root, goal_id=self.c['goal_id'])
        if summary and summary.get('status') == 'STATE_UNAVAILABLE':
            raise RuntimeError('Task Guard ledger unavailable: ' + str(summary.get('reason')))
        if summary and summary.get('paused_tasks'):
            return [item for item in summary['paused_tasks'] if task_id is None or item == task_id]
        return []

    def run(self) -> str:
        with (self.dir / 'lock').open('a', encoding='utf-8') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self.path.exists():
                self.s = json.loads(self.path.read_text(encoding='utf-8'))
                if self.s.get('fingerprints') != self.fp:
                    raise RuntimeError('goal version changed; reconcile/archive')
                if self.s.get('mode') == 'verify':
                    # Promote verify-only state into a full Goal V2 run
                    self.s = {
                        'goal_id': self.c['goal_id'],
                        'version': self.c['version'],
                        'mode': 'run',
                        'round': 0,
                        'fingerprints': self.fp,
                        'started': time.time(),
                        'sessions': [],
                        'previous': None,
                        'stall': 0,
                        'chief': None,
                    }
                    self.save('READY')
                else:
                    if self.s['phase'] in TERMINAL:
                        return self.s['phase']
                    # Ambiguous dispatch/verification is never automatically repeated.
                    if self.s['phase'] != 'READY':
                        return 'RECONCILE_REQUIRED'
            else:
                self.s = {
                    'goal_id': self.c['goal_id'],
                    'version': self.c['version'],
                    'mode': 'run',
                    'round': 0,
                    'fingerprints': self.fp,
                    'started': time.time(),
                    'sessions': [],
                    'previous': None,
                    'stall': 0,
                    'chief': None,
                }
                self.save('READY')
            try:
                return self.loop()
            except Exception as e:
                self.save('BLOCKED', reason=type(e).__name__ + ': ' + str(e)[:500])
                return 'BLOCKED'

    def resume(self, *, confirm_reconciled: bool = False, note: str = '') -> str:
        """Fail-closed resume: never re-dispatches uncertain writes without verification."""
        with (self.dir / 'lock').open('a', encoding='utf-8') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not self.path.exists():
                return 'NOT_INITIALIZED'
            self.s = json.loads(self.path.read_text(encoding='utf-8'))
            if self.s.get('fingerprints') != self.fp:
                raise RuntimeError('goal version changed; reconcile/archive')
            phase = self.s.get('phase')
            if phase == 'PASS':
                return 'PASS'
            if self.s.get('pending_round') is not None or (
                getattr(self.a, 'requires_task_ownership', False)
                and phase in {'DISPATCHING', 'WAITING', 'RECOVERING'}
                and phase != 'READY'
            ):
                if not confirm_reconciled:
                    return 'RECONCILE_REQUIRED'
                if not self.intact():
                    return self.stop('BLOCKED', 'protected inputs changed before resume')
                try:
                    pending = self.s.get('pending_round')
                    receipt = self.s.get('receipt')
                    if pending is None or not isinstance(receipt, dict) or not receipt.get('task_contract'):
                        return self.stop('BLOCKED', 'unresolved dispatch lacks a durable task receipt')
                    outcome = self.finish_owned_round(receipt)
                    return self.loop() if outcome is None else outcome
                except Exception as e:
                    return self.stop('BLOCKED', type(e).__name__ + ': ' + str(e)[:500])
            if phase == 'READY':
                try:
                    return self.loop()
                except Exception as e:
                    self.save('BLOCKED', reason=type(e).__name__ + ': ' + str(e)[:500])
                    return 'BLOCKED'
            # Ambiguous or stopped states require explicit operator reconciliation confirmation
            if not confirm_reconciled:
                return 'RECONCILE_REQUIRED'
            if not self.intact():
                return self.stop('BLOCKED', 'protected inputs changed before resume')
            if self.a.quiescent(self.s.get('sessions', [])) is not True:
                return self.stop('BLOCKED', 'old writers not confirmed stopped before resume')
            paused = self._task_guard_paused()
            if paused:
                return self.stop('REPLAN_REQUIRED', f"task guard still paused for {paused}; run admin.mjs approve first")
            # Layered recovery budget gate: enforce max recoveries, elapsed time, recorded tokens, and effective progress.
            b = self.c['budget']
            max_recoveries = int(b.get('max_recoveries', 2))
            used_recoveries = int(self.s.get('recoveries', 0))
            if used_recoveries >= max_recoveries:
                return self.stop('BUDGET_LIMIT', f'recoveries exhausted ({used_recoveries}/{max_recoveries})')
            started = self.s.get('started')
            if isinstance(started, (int, float)) and time.time() - started >= b['max_seconds']:
                return self.stop('BUDGET_LIMIT', 'elapsed before resume')
            usage = self.recorded_input()
            if type(usage) is not int or usage < 0:
                return self.stop('BLOCKED', 'task usage unknown before resume')
            if usage >= b['max_recorded_input']:
                return self.stop('BUDGET_LIMIT', 'recorded input before resume')
            next_round = int(self.s.get('round', 0))
            if (
                used_recoveries > 0
                and self.s.get('last_recovery_round') == next_round
                and int(self.s.get('stall', 0)) > 0
            ):
                return self.stop('STALLED', 'no effective progress between recoveries; require replan')
            # Advance to RECOVERING -> READY; next loop starts by verifying workspace before any dispatch!
            self.save(
                'RECOVERING',
                recovered_from=phase,
                reconcile_note=note[:512] if note else 'operator confirmed reconciled',
                round=next_round,
                recoveries=used_recoveries + 1,
                last_recovery_round=next_round,
                recorded_input=usage,
            )
            self.save('READY', round=next_round)
            try:
                return self.loop()
            except Exception as e:
                self.save('BLOCKED', reason=type(e).__name__ + ': ' + str(e)[:500])
                return 'BLOCKED'

    def stop(self, phase: str, reason: str) -> str:
        self.save(phase, reason=reason)
        return phase

    def task_packet(self, round_number: int) -> dict:
        approved = self.c.get('task_contract') or {}
        seed = approved.get('task_id')
        if seed is None:
            goal = self.c['goal_id'].encode('utf-8')
            seed = 'goal-' + hashlib.sha256(goal).hexdigest()[:16]
        return {
            'task_id': f"{seed}-v{self.c['version']}-r{round_number}",
            'owner_role': 'builder',
            'owner_session': None,
            'plan_version': approved.get('plan_version', 1),
            'dispatch_id': f"{seed}-v{self.c['version']}-r{round_number}-dispatch",
        }

    def finish_owned_round(self, receipt: dict) -> str | None:
        """Reconcile only the existing logical task, then return to independent verification."""
        budget = self.c['budget']
        elapsed = time.time() - self.s['started']
        remaining = budget['max_seconds'] - elapsed
        if remaining <= 0:
            return self.stop('BUDGET_LIMIT', 'elapsed while reconciling existing task')
        task = receipt['task_contract']
        round_number = self.s['pending_round']
        if task != self.task_packet(round_number) or receipt.get('goal_id') != self.c['goal_id']:
            return self.stop('BLOCKED', 'owned receipt does not match the approved round')
        outcome = self.a.reconcile_owned_round(receipt, remaining)
        children, builders = receipt.get('children'), receipt.get('builders')
        chief = receipt.get('chief')
        if (not isinstance(chief, str) or not chief
            or not isinstance(children, list) or not all(isinstance(s, str) and s for s in children)
            or not isinstance(builders, list) or not all(isinstance(s, str) and s for s in builders)
            or chief in children or not set(builders) <= set(children)):
            return self.stop('BLOCKED', 'invalid owned reconciliation receipt')
        sessions = list(dict.fromkeys(self.s.get('sessions', []) + [chief] + children))
        observed = receipt.get('recovery_count', 0)
        counted = self.s.get('round_recovery_count', 0)
        if type(observed) is not int or observed < 0:
            return self.stop('BLOCKED', 'invalid recovery count')
        recoveries = self.s.get('recoveries', 0) + max(0, observed - counted)
        self.save('WAITING', receipt=receipt, chief=chief, sessions=sessions,
                  recoveries=recoveries, round_recovery_count=max(observed, counted))
        if recoveries > budget.get('max_recoveries', 2):
            return self.stop('BUDGET_LIMIT', 'cumulative recovery limit')
        if outcome != 'COMPLETED':
            phase = outcome if outcome in ('REPLAN_REQUIRED', 'BLOCKED') else 'BLOCKED'
            return self.stop(phase, receipt.get('reconcile_reason') or 'owned task completion unconfirmed')
        if len(builders) != 1 or self.a.completed_builders(receipt) is not True:
            return self.stop('BLOCKED', 'no authoritative owned Builder completion')
        if not self.intact() or self.a.quiescent(sessions) is not True:
            return self.stop('BLOCKED', 'writer or verification assets not reconciled')
        usage = self.recorded_input()
        if type(usage) is not int or usage < 0:
            return self.stop('BLOCKED', 'task usage unknown after reconciliation')
        if usage > budget['max_recorded_input'] or time.time() - self.s['started'] > budget['max_seconds']:
            return self.stop('BUDGET_LIMIT', 'cumulative task budget exceeded')
        if self._task_guard_paused(task['task_id']):
            return self.stop('REPLAN_REQUIRED', 'owned task paused by Task Guard')
        self.save('READY', round=round_number, pending_round=None, receipt=None, recorded_input=usage)
        return None

    def recorded_input(self) -> int | None:
        base = self.a.recorded_input(self.s.get('sessions', []))
        charges = self.s.get('review_usage', {})
        if type(base) is not int or base < 0 or any(type(n) is not int or n < 0 for n in charges.values()):
            return None
        return base + sum(charges.values())

    def review_candidate(self) -> str:
        remaining = self.c['budget']['max_seconds'] - (time.time() - self.s['started'])
        if remaining <= 0:
            raise TimeoutError('elapsed before candidate verification')
        return candidate_fingerprint(self.root, remaining)

    def record_minutes(self, review, receipt):
        from .review_records import record_authority_from_environment, save_review

        authorization, record_scope = record_authority_from_environment(
            self.root, self.c['goal_id'], self.c['version'],
        )
        draft = {
            'review_id': review['review_id'], 'question': review['request']['question'],
            'participants': receipt['participants'], 'consensus': receipt.get('consensus', []),
            'objections': receipt['objections'], 'chief_response': receipt['chief_response'],
            'rejected_options': receipt.get('rejected_options', []), 'pending': receipt.get('pending', []),
            'next_step': receipt['recommendation'], 'disposition': receipt['disposition'],
            'candidate': review['request']['candidate'], 'observed_at': review.get('observed_at') or review.get('completed_at'),
            'evidence_refs': [receipt['chief_evidence_ref']] if receipt['chief_evidence_ref'] else [],
            'status': 'COMPLETED' if review['status'] == 'COMPLETED' else 'INTERRUPTED',
        }
        result = save_review(
            workspace=self.root, authorization=authorization, scope=record_scope, review=draft,
            expected_revision=review.get('minutes_revision'),
        )
        return {
            'minutes_status': result['status'], 'minutes_ref': result.get('ref'),
            'minutes_reason': result.get('reason'), 'minutes_revision': result.get('revision'),
            'minutes_draft': result.get('draft'),
        }

    def review_handoff(self):
        from .review_records import read_handoff, record_authority_from_environment

        authorization, scope = record_authority_from_environment(self.root, self.c['goal_id'], self.c['version'])
        handoff = read_handoff(workspace=self.root, authorization=authorization, scope=scope)
        summary = {key: handoff[key] for key in ('status', 'ref', 'reason') if key in handoff}
        if handoff['status'] == 'LOADED':
            summary['active_decisions'] = [row['content']['decision_id'] for row in handoff['active_decisions']]
            summary['pending_reviews'] = [row['review_id'] for row in handoff['pending']]
            summary['evidence_refs'] = handoff['evidence_refs'][:16]
        return summary

    def review_gate(self, due, required) -> str | None:
        prior = self.s.get('review') or {}
        mode = self.c.get('review_mode', 'observe')
        pending = prior.get('intent') is not None and prior['status'] in ('INTENT', 'RESULT_UNKNOWN')
        if not due['triggers'] and not pending:
            return None
        try:
            candidate = self.review_candidate()
        except (TimeoutError, subprocess.TimeoutExpired):
            return self.stop('BUDGET_LIMIT', 'elapsed while checking review candidate')
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return self.stop('BLOCKED', str(exc)[:256])
        evidence = canonical_digest({
            'required': required,
            'logs': [digest(Path(log)) for log in self.s.get('verify_logs', [])],
            'approved': self.fp,
        })
        scope = {'project': str(self.root), 'goal_id': self.c['goal_id'], 'version': self.c['version']}
        review_id = 'review-' + canonical_digest([scope, 'AC_REWORK', candidate, evidence])
        request = {
            'review_id': review_id, 'scope': scope, 'candidate': candidate,
            'required_roles': list(REQUIRED_ROLES), 'evidence': evidence,
            'verification': required, 'evidence_refs': self.s.get('verify_logs', []),
            'plan_version': (self.c.get('task_contract') or {}).get('plan_version', 1),
            'question': 'Should the current repair strategy continue within the approved goal and plan?',
            'triggers': due['triggers'], 'regressed_ac': due['regressed_ac'],
        }
        history = dict(self.s.get('review_history', {}))
        review = history.get(review_id, {
            'review_id': review_id, 'request': request, 'mode': mode,
            'triggers': due['triggers'], 'regressed_ac': due['regressed_ac'],
            'supersedes': prior.get('review_id'), 'status': 'DUE', 'minutes_status': 'DRAFT',
            'observed_at': datetime.now(timezone.utc).isoformat(),
        })
        if pending:
            review = prior

        def persist(**fields):
            nonlocal review
            review = {**review, **fields}
            history[review['review_id']] = review
            self.save('EVALUATED', review=review, review_history=history)

        def save_minutes(receipt):
            try:
                minutes = self.record_minutes(review, receipt)
            except (OSError, RuntimeError, ValueError) as exc:
                persist(minutes_status='FAILED', minutes_reason=str(exc)[:256])
            else:
                persist(**minutes)

        def record_interruption():
            if review.get('minutes_draft') or review.get('minutes_revision') or review.get('receipt'):
                return
            save_minutes({
                'participants': [], 'objections': [], 'chief_response': {},
                'recommendation': 'Reconcile the original review before dispatch.',
                'pending': ['Authoritative review outcome and stopped-state confirmation'],
                'disposition': 'BLOCKED', 'chief_evidence_ref': None,
            })

        # Observation collects deterministic triggers without starting new model sessions.
        if mode == 'observe' and not pending:
            persist(status='NOT_DISPATCHED', reason='observe mode; no independent review requested')
            return None
        if not review.get('intent'):
            persist(request={**review['request'], 'handoff': self.review_handoff()})
        persisted_request = review['request']
        remaining = self.c['budget']['max_seconds'] - (time.time() - self.s['started'])
        if remaining <= 0:
            return self.stop('BUDGET_LIMIT', 'elapsed before review')
        wire_request = {**persisted_request, 'max_seconds': remaining}
        if pending or review['status'] == 'COMPLETED':
            # Reload semantic content from the trusted host, including on cache reuse.
            reconcile = getattr(self.a, 'reconcile_review', None)
            try:
                receipt = reconcile(wire_request, review['intent']) if callable(reconcile) else None
            except (OSError, RuntimeError) as exc:
                persist(status='RESULT_UNKNOWN', reason='unable to query original review')
                record_interruption()
                return self.stop('BLOCKED', str(exc)[:256])
            if review['status'] == 'COMPLETED' and receipt != review['receipt']:
                persist(status='RESULT_UNKNOWN', reason='original completed receipt no longer matches')
                return self.stop('BLOCKED', review['reason'])
        else:
            start = getattr(self.a, 'review', None)

            def prepared(intent):
                if not matches(persisted_request, intent) or intent.get('state') != 'INTENT':
                    raise RuntimeError('invalid review admission intent')
                persist(status='INTENT', intent=intent, reason='review admission pending')

            persist()
            try:
                receipt = start(wire_request, on_prepared=prepared) if callable(start) else None
            except (OSError, RuntimeError) as exc:
                if review.get('intent'):
                    persist(status='RESULT_UNKNOWN', reason='review request interrupted')
                    record_interruption()
                else:
                    persist(status='NOT_DISPATCHED', reason='review capability failed before admission')
                return self.stop('BLOCKED', str(exc)[:256])
            if not review.get('intent'):
                persist(status='NOT_DISPATCHED', reason='verified read-only review capability unavailable')
                return self.stop('BLOCKED', review['reason'])
        if (pending and matches(persisted_request, receipt) and receipt.get('status') == 'NOT_CREATED'
                and receipt.get('host_scope') == review['intent'].get('host_scope')
                and receipt.get('isolated_read_only') is True and receipt.get('sessions') == []):
            persist(status='NOT_DISPATCHED', intent=None, reason='host confirmed review not created')
            return self.stop('BLOCKED', review['reason'])
        if (not valid_completion(persisted_request, receipt)
                or receipt.get('host_scope') != review['intent'].get('host_scope')):
            sessions = receipt.get('sessions', []) if matches(persisted_request, receipt) else []
            persist(status='RESULT_UNKNOWN', sessions=sessions, reason='trusted review completion unresolved')
            record_interruption()
            return self.stop('BLOCKED', review['reason'])
        if review['status'] != 'COMPLETED':
            persist(status='RESULT_UNKNOWN', sessions=[
                {'role': row['role'], 'session_id': row['session_id']} for row in receipt['sessions']
            ], reason='review completed; verifying stopped state and usage')

        if not self.intact() or self.a.quiescent(self.s['sessions']) is not True:
            return self.stop('BLOCKED', 'protected inputs or writers changed during review')
        quiet = getattr(self.a, 'review_quiescent', None)
        remaining = self.c['budget']['max_seconds'] - (time.time() - self.s['started'])
        if remaining <= 0:
            return self.stop('BUDGET_LIMIT', 'elapsed during review')
        if not callable(quiet) or quiet({**receipt, 'max_seconds': remaining}) is not True:
            return self.stop('BLOCKED', 'review sessions not confirmed stopped')
        charges = dict(self.s.get('review_usage', {}))
        for row in receipt['sessions']:
            key = row['session_id']
            if key in self.s['sessions'] or charges.get(key, row['recorded_input']) != row['recorded_input']:
                return self.stop('BLOCKED', 'review usage conflicts with an existing session')
            charges[key] = row['recorded_input']
        self.save('EVALUATED', review_usage=charges)
        persist(
            status='COMPLETED', receipt=receipt, disposition=receipt['disposition'],
            completed_at=review.get('completed_at') or datetime.now(timezone.utc).isoformat(),
            sessions=[{'role': row['role'], 'session_id': row['session_id']} for row in receipt['sessions']],
            reason='trusted independent review completed',
        )
        if review['minutes_status'] != 'SAVED' or review.get('minutes_kind') != 'COMPLETED':
            save_minutes(receipt)
            persist(minutes_kind='COMPLETED')
        usage = self.recorded_input()
        budget = self.c['budget']
        if type(usage) is not int:
            return self.stop('BLOCKED', 'cumulative input unknown after review')
        if usage >= budget['max_recorded_input'] or time.time() - self.s['started'] >= budget['max_seconds']:
            return self.stop('BUDGET_LIMIT', 'cumulative budget exhausted after review')
        if review['review_id'] != review_id:
            return self.stop('BLOCKED', 'candidate or evidence changed; reconcile before a new review')
        try:
            current_candidate = self.review_candidate()
        except (TimeoutError, subprocess.TimeoutExpired):
            return self.stop('BUDGET_LIMIT', 'elapsed while rechecking candidate')
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return self.stop('BLOCKED', str(exc)[:256])
        if current_candidate != candidate:
            return self.stop('BLOCKED', 'candidate changed during review; verify again before proceeding')
        if not self.intact() or self.a.quiescent(self.s['sessions']) is not True:
            return self.stop('BLOCKED', 'protected inputs or writers changed before implementation')
        if self._task_guard_paused():
            return self.stop('REPLAN_REQUIRED', 'task guard paused related tasks during review')
        if receipt['disposition'] != 'CONTINUE':
            return self.stop(receipt['disposition'], 'independent review: ' + receipt['recommendation'])
        return None

    def loop(self) -> str:
        b = self.c['budget']
        while True:
            if not self.intact():
                return self.stop('BLOCKED', 'protected inputs changed')
            if self.a.quiescent(self.s['sessions']) is not True:
                return self.stop('BLOCKED', 'writers not confirmed stopped')
            if time.time() - self.s['started'] >= b['max_seconds']:
                return self.stop('BUDGET_LIMIT', 'elapsed')
            self.save('VERIFYING')
            result = self.verify()
            required = {a['id']: result.get(a['id'], 'BLOCKED') for a in self.c['acceptance'] if a['required']}
            same_round = self.s.get('evaluated_round') == self.s['round']
            prev = self.s.get('comparison_base') if same_round else self.s['previous']
            observed = review_causes(prev, required, 0)
            regression = bool(observed['regressed_ac'])
            improved = bool(prev and not regression and any(v == 'PASS' and prev.get(k) != 'PASS' for k, v in required.items()))
            prior_stall = self.s.get('comparison_stall', 0) if same_round else self.s['stall']
            stall = 0 if improved or prev is None else prior_stall + 1
            due = review_causes(prev, required, stall)
            self.save(
                'EVALUATED', verification=result, previous=required, stall=stall, regression=regression,
                review_due=due, evaluated_round=self.s['round'], comparison_base=prev,
                comparison_stall=prior_stall,
            )
            if not self.intact():
                return self.stop('BLOCKED', 'protected inputs changed')
            if 'BLOCKED' in required.values():
                return self.stop('BLOCKED', self.s.get('verify_error', 'verifier error'))
            if all(v == 'PASS' for v in required.values()):
                usage = self.recorded_input()
                elapsed = time.time() - self.s['started']
                review_unresolved = (self.s.get('review') or {}).get('status') in ('INTENT', 'RESULT_UNKNOWN')
                budget_status = (
                    'UNKNOWN' if type(usage) is not int or usage < 0 or review_unresolved
                    else 'EXCEEDED' if usage > b['max_recorded_input'] or elapsed > b['max_seconds']
                    else 'WITHIN'
                )
                self.save(
                    'EVALUATED',
                    functional_status='PASS',
                    budget_status=budget_status,
                    recorded_input=usage,
                    elapsed_seconds=elapsed,
                )
                final_phase = (
                    'PASS' if budget_status == 'WITHIN'
                    else 'BUDGET_LIMIT' if budget_status == 'EXCEEDED'
                    else 'BLOCKED'
                )
                return self.stop(final_phase, 'functional acceptance passed; budget ' + budget_status)
            if 'FAIL' not in required.values():
                return self.stop('USER_REVIEW', 'human AC pending')
            if not getattr(self.a, 'requires_task_ownership', False):
                paused = self._task_guard_paused()
                if paused:
                    return self.stop('REPLAN_REQUIRED', f"task guard paused tasks: {paused}")
            if self.s['round'] >= b['max_rounds']:
                return self.stop('BUDGET_LIMIT', 'rounds')
            usage = self.recorded_input()
            if type(usage) is not int or usage < 0:
                return self.stop('BLOCKED', 'task usage unknown')
            if usage >= b['max_recorded_input']:
                return self.stop('BUDGET_LIMIT', 'recorded input')
            advice = self.a.context_advice(self.s['chief']) if self.s['chief'] else 'CONTINUE'
            if advice in ('COMPACT_AT_BOUNDARY', 'RISK_REVIEW', 'CAPACITY_REVIEW', 'CHECKPOINT_AT_BOUNDARY'):
                self.save('CHECKPOINT', advice=advice)
                if self.a.boundary(self.s, advice) is not True:
                    return self.stop('BLOCKED', 'boundary requires reconciliation')
            elif advice not in ('CONTINUE', 'OBSERVE'):
                return self.stop('BLOCKED', 'unknown context advice')

            if not self.intact() or self.a.quiescent(self.s['sessions']) is not True:
                return self.stop('BLOCKED', 'protected inputs or writers changed before rework')
            if time.time() - self.s['started'] >= b['max_seconds']:
                return self.stop('BUDGET_LIMIT', 'elapsed before rework')
            outcome = self.review_gate(due, required)
            if outcome is not None:
                return outcome
            if stall >= b['stall_rounds']:
                review = self.s.get('review') or {}
                rid = review.get('review_id')
                used = set(self.s.get('stall_review_ids') or [])
                dispatched = set(self.s.get('dispatched_review_ids') or [])
                if (not due['triggers']
                        or not rid
                        or review.get('status') != 'COMPLETED'
                        or review.get('disposition') != 'CONTINUE'
                        or rid in used
                        or rid in dispatched
                        or self.s.get('stall_review_round') == self.s['round']):
                    return self.stop('STALLED', 'no progress; independent review unavailable or already used')
                used.add(rid)
                self.save('EVALUATED', stall_review_round=self.s['round'], stall_review_ids=sorted(used))
            usage = self.recorded_input()
            if type(usage) is not int or usage < 0:
                return self.stop('BLOCKED', 'task usage unknown before dispatch')
            if usage >= b['max_recorded_input'] or time.time() - self.s['started'] >= b['max_seconds']:
                return self.stop('BUDGET_LIMIT', 'cumulative budget before dispatch')
            review = self.s.get('review') or {}
            dispatched = set(self.s.get('dispatched_review_ids') or [])
            if due['triggers'] and review.get('status') == 'COMPLETED' and review.get('review_id'):
                dispatched.add(review['review_id'])
            self.save(
                'REWORK',
                functional_status='FAIL',
                recorded_input=usage,
                dispatched_review_ids=sorted(dispatched),
            )
            packet = {
                'goal_id': self.c['goal_id'],
                'version': self.c['version'],
                'goal_file': self.c['goal_file'],
                'round': self.s['round'] + 1,
                'verification': result,
                'regression': regression,
                'decision_review': bool(due['triggers']),
                'evidence_dir': str(self.dir),
                'chief': self.s['chief'],
            }
            if due['triggers'] and review.get('status') == 'COMPLETED':
                packet['review_ref'] = review['review_id']
                packet['review_disposition'] = review['disposition']
            ownership_required = getattr(self.a, 'requires_task_ownership', False)
            if ownership_required:
                packet['task_contract'] = self.task_packet(packet['round'])
                packet['task_budget'] = {
                    'started_at_ms': int(self.s['started'] * 1000),
                    'max_elapsed_ms': b['max_seconds'] * 1000,
                    'max_recorded_input': b['max_recorded_input'],
                    'max_recoveries': b.get('max_recoveries', 2),
                    'recorded_input_before_round': usage,
                    'recoveries_before_round': self.s.get('recoveries', 0),
                }
            if len(json.dumps(packet, ensure_ascii=False).encode('utf-8')) > 12000:
                return self.stop('BLOCKED', 'handoff too large')
            self.save('DISPATCHING', packet=packet)
            if ownership_required:
                self.save('DISPATCHING', pending_round=packet['round'], receipt=None,
                          round_recovery_count=0)

                def record_prepared(receipt: dict) -> None:
                    self.save('DISPATCHING', chief=receipt['chief'], receipt=receipt)

                receipt = self.a.dispatch(packet, on_prepared=record_prepared)
                self.save('WAITING', receipt=receipt)
                outcome = self.finish_owned_round(receipt)
                if outcome is not None:
                    return outcome
                continue
            receipt = self.a.dispatch(packet)
            chief = receipt['chief']
            children = receipt['children']
            builders = receipt['builders']
            if (
                not isinstance(chief, str) or not chief
                or not isinstance(children, list) or not all(isinstance(x, str) and x for x in children)
                or not isinstance(builders, list)
                or len(set(children)) != len(children)
                or chief in children
                or not set(builders) <= set(children)
            ):
                raise RuntimeError('invalid receipt')
            sessions = list(dict.fromkeys(self.s['sessions'] + [chief] + children))
            self.save('WAITING', chief=chief, sessions=sessions, receipt=receipt)
            outcome = self.a.wait(receipt, max(0, b['max_seconds'] - (time.time() - self.s['started'])))
            children = receipt['children']
            builders = receipt['builders']
            if (
                not isinstance(children, list) or not all(isinstance(x, str) and x for x in children)
                or chief in children
                or not isinstance(builders, list)
                or not set(builders) <= set(children)
            ):
                raise RuntimeError('invalid final receipt')
            sessions = list(dict.fromkeys(sessions + children))
            self.save('WAITING', sessions=sessions, receipt=receipt)
            if outcome not in ('COMPLETED', 'RETHINK', 'REPLAN_REQUIRED', 'BLOCKED'):
                return self.stop('BLOCKED', 'completion unknown')
            if self.a.quiescent(sessions) is not True:
                return self.stop('BLOCKED', 'active writers')
            if outcome != 'COMPLETED':
                return self.stop(outcome, 'chief decision')
            if not builders or self.a.completed_builders(receipt) is not True:
                return self.stop('BLOCKED', 'no authoritative Builder completion')
            paused_after = self._task_guard_paused()
            if paused_after:
                return self.stop('REPLAN_REQUIRED', f"task guard paused tasks after round: {paused_after}")
            self.save('READY', round=self.s['round'] + 1)
