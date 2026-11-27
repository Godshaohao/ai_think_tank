#!/usr/bin/env python3
"""Local wiki snapshot publication with static gate and atomically replaced pointer.

NOT a production approval, enterprise IAM, or transactional vector-index manager.
No write without --publish/--rollback and a structurally valid review receipt.
"""
from __future__ import annotations
import argparse
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from wiki_common import safe_json_dump
from lint_wiki import lint

REVIEW_GATES=['static_lint_passed','semantic_review_passed','acl_review_passed','regression_passed']


def read_current(releases:Path):
    p=releases/'current.json'
    if not p.exists(): return None
    val=json.loads(p.read_text(encoding='utf-8'))
    return val.get('snapshot_id')


def ensure_safe_files(candidate:Path):
    for p in candidate.rglob('*'):
        if p.is_symlink():
            raise ValueError(f'Unsafe symlink in candidate: {p}')


def check_review(review_file:Path,base_id,expected_candidate):
    review=json.loads(review_file.read_text(encoding='utf-8'))
    if any(review.get(k) is not True for k in REVIEW_GATES):
        raise ValueError('All review gates must be explicitly true (not a semantic guarantee)')
    reviewer=review.get('reviewer','').strip()
    if not reviewer or 'names' in reviewer.lower() or reviewer.lower() in {'example','template','tbd'}:
        raise ValueError('Review must name a real reviewer; sample template is not approved')
    if not review.get('reviewed_at'):
        raise ValueError('reviewed_at missing')
    if review.get('candidate_id') != expected_candidate:
        raise ValueError('receipt candidate_id must match candidate directory name')
    if review.get('base_snapshot_id') != base_id:
        raise ValueError(f'Optimistic concurrency conflict: base={review.get("base_snapshot_id")}, current={base_id}')
    return review


class ExclusiveLock:
    def __init__(self,path): self.path=path; self.fd=None
    def __enter__(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        try:
            self.fd=os.open(self.path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        except FileExistsError:
            raise RuntimeError(f'Another publication is active (lock: {self.path}); investigate before deleting stale lock')
        os.write(self.fd,str(os.getpid()).encode()); return self
    def __exit__(self,*_):
        if self.fd is not None: os.close(self.fd)
        self.path.unlink(missing_ok=True)


def atomic_pointer(releases, snapshot_id, previous, operation, review):
    payload={'snapshot_id':snapshot_id,'previous_snapshot_id':previous,'operation':operation,
             'published_at':datetime.now(timezone.utc).isoformat(),'reviewer':review['reviewer']}
    fd,tmp=tempfile.mkstemp(prefix='.current-',dir=releases)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as out:
            out.write(safe_json_dump(payload)+'\n'); out.flush(); os.fsync(out.fileno())
        os.replace(tmp,releases/'current.json')
    finally:
        if os.path.exists(tmp): os.unlink(tmp)


def publish(candidate:Path,releases:Path,review_file:Path|None,execute:bool,rollback:str|None=None):
    candidate=candidate.resolve(); releases=releases.resolve()
    if rollback and not execute:
        raise ValueError('--rollback requires --publish and independent approval')
    if rollback:
        # Recovery must remain possible when the working candidate is broken or absent.
        if not review_file:
            raise ValueError('--review-file required for rollback')
        with ExclusiveLock(releases/'.publish.lock'):
            base=read_current(releases)
            review=check_review(review_file,base,candidate.name)
            if '/' in rollback or '\\' in rollback or rollback in {'.','..'}:
                raise ValueError('unsafe snapshot ID')
            target=releases/'snapshots'/rollback
            if not target.is_dir() or target.is_symlink():
                raise ValueError(f'snapshot not found or unsafe: {rollback}')
            if lint(target)['summary']['errors']:
                raise ValueError('Rollback target fails static lint')
            # External IAM/ACL still must prevent re-exposure of revoked sources.
            atomic_pointer(releases,rollback,base,'ROLLBACK',review)
            return {'mode':'ROLLED_BACK','from':base,'to':rollback}
    if not candidate.is_dir(): raise ValueError('candidate dir missing')
    ensure_safe_files(candidate)
    report=lint(candidate)
    if report['summary']['errors']:
        raise ValueError(f'Candidate static lint failed: {report["summary"]}')
    if not execute:
        return {'mode':'DRY_RUN','candidate':str(candidate),'lint':report['summary'],'current_snapshot':read_current(releases)}
    if not review_file: raise ValueError('--review-file required for write')
    with ExclusiveLock(releases/'.publish.lock'):
        base=read_current(releases)
        review=check_review(review_file,base,candidate.name)
        snapshots=releases/'snapshots'
        snapshots.mkdir(parents=True,exist_ok=True)
        snapshot_id=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')+'-'+uuid4().hex[:8]
        temp=snapshots/('.staging-'+snapshot_id)
        target=snapshots/snapshot_id
        try:
            shutil.copytree(candidate,temp)
            if lint(temp, source_base=candidate)['summary']['errors']:
                raise ValueError('staged snapshot failed lint')
            (temp/'RELEASE_META.json').write_text(safe_json_dump({
                'snapshot_id':snapshot_id,'base_snapshot_id':base,'reviewer':review['reviewer'],
                'source_root':str(candidate),
                'reviewed_at':review['reviewed_at'],
                'notes':'Static-only gate; semantic and ACL review rely on human receipt.'})+'\n',encoding='utf-8')
            os.rename(temp,target)
            atomic_pointer(releases,snapshot_id,base,'PUBLISH',review)
        finally:
            if temp.exists(): shutil.rmtree(temp)
        return {'mode':'PUBLISHED_LOCAL_SNAPSHOT','from':base,'to':snapshot_id,
                'notice':'Not an enterprise IAM/semantic verification guarantee.'}


def main(argv=None):
    ap=argparse.ArgumentParser()
    ap.add_argument('--candidate',required=True,type=Path)
    ap.add_argument('--releases',required=True,type=Path)
    ap.add_argument('--publish',action='store_true')
    ap.add_argument('--rollback',type=str,help='snapshot ID; requires --publish and fresh review receipt')
    ap.add_argument('--review-file',type=Path)
    args=ap.parse_args(argv)
    try:
        res=publish(args.candidate,args.releases,args.review_file,args.publish,args.rollback)
    except (ValueError,OSError,RuntimeError,json.JSONDecodeError) as exc:
        print(safe_json_dump({'status':'ERROR','error':str(exc)}),file=sys.stderr)
        return 1
    print(safe_json_dump(res));return 0

if __name__=='__main__':
    sys.exit(main())
