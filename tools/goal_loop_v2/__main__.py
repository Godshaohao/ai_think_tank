"""Unified CLI for Goal Loop V2 and its task records."""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path

from .controller import Controller, get_status, verify_once
from .review_records import add_record_commands, run_record_command


def _load_adapter(adapter_path: str):
    path = Path(adapter_path).resolve()
    spec = importlib.util.spec_from_file_location('host_adapter', path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'unable to load adapter: {path}')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.create_adapter()


def _exit_code(phase: str) -> int:
    if phase == 'PASS':
        return 0
    if phase == 'FAIL':
        return 1
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='python3 -m goal_loop_v2',
        description='AI Think Tank Goal Loop V2 and scoped deliberation records.',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    p_verify = sub.add_parser('verify', help='Single independent external verification (no model or adapter).')
    p_verify.add_argument('--workspace', required=True)
    p_verify.add_argument('--contract', required=True)
    p_verify.add_argument('--json', action='store_true')

    p_run = sub.add_parser('run', help='Start or continue a V2 Goal Loop using a trusted host adapter.')
    p_run.add_argument('--workspace', required=True)
    p_run.add_argument('--contract', required=True)
    p_run.add_argument('--adapter', required=True, help='trusted local Python adapter, explicitly approved')
    p_run.add_argument('--json', action='store_true')

    p_status = sub.add_parser('status', help='Inspect Goal, verification, budget, and Task Guard state (read-only).')
    p_status.add_argument('--workspace', required=True)
    p_status.add_argument('--contract', required=False)
    p_status.add_argument('--json', action='store_true')

    p_resume = sub.add_parser('resume', help='Recover an interrupted Goal run after explicit reconciliation.')
    p_resume.add_argument('--workspace', required=True)
    p_resume.add_argument('--contract', required=True)
    p_resume.add_argument('--adapter', required=True, help='trusted local Python adapter, explicitly approved')
    p_resume.add_argument('--confirm-reconciled', action='store_true',
                          help='confirm disk state and old writers have been manually reconciled')
    p_resume.add_argument('--note', default='', help='audit note explaining reconciliation')
    p_resume.add_argument('--json', action='store_true')

    add_record_commands(sub)
    args = parser.parse_args(argv)

    if args.command in {'review-save', 'review-approve', 'review-handoff'}:
        return run_record_command(args)

    if args.command == 'verify':
        record = verify_once(args.workspace, args.contract)
        if args.json:
            print(json.dumps(record, ensure_ascii=False, indent=2))
        else:
            print(f"{record['phase']} ({record['reason']})")
        return _exit_code(record['phase'])

    if args.command == 'status':
        info = get_status(args.workspace, args.contract)
        if args.json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            print(f"phase={info['phase']} round={info.get('round', 0)} goal={info.get('goal_id')} reason={info.get('reason')}")
        return 0

    if args.command == 'run':
        adapter = _load_adapter(args.adapter)
        phase = Controller(args.workspace, args.contract, adapter).run()
        if args.json:
            print(json.dumps(get_status(args.workspace, args.contract), ensure_ascii=False, indent=2))
        else:
            print(phase)
        return _exit_code(phase)

    if args.command == 'resume':
        adapter = _load_adapter(args.adapter)
        phase = Controller(args.workspace, args.contract, adapter).resume(
            confirm_reconciled=args.confirm_reconciled,
            note=args.note,
        )
        if args.json:
            print(json.dumps(get_status(args.workspace, args.contract), ensure_ascii=False, indent=2))
        else:
            print(phase)
        return _exit_code(phase)

    return 2


if __name__ == '__main__':
    raise SystemExit(main())
