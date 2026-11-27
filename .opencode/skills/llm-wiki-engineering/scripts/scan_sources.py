#!/usr/bin/env python3
"""Incremental change detection of SOURCE FILE BYTES, not of IP logical versions.

SHA-256 is optional; default size+mtime_ns is cheaper but can miss adversarial
or same-size/timestamp-preserving changes. Moves appear as removal + addition.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from wiki_common import safe_json_dump

SUFFIXES={'.pdf','.md','.txt','.docx','.pptx','.csv','.xlsx','.json','.html','.lef','.lib','.v','.sv','.sdc','.upf','.cpf','.spef'}


def scan(root:Path, previous:dict|None=None, with_hash=False):
    root=root.resolve()
    if not root.is_dir():
        raise ValueError(f'Source directory not found: {root}')
    old=(previous or {}).get('files',{})
    new={}
    for file in sorted(root.rglob('*')):
        if not file.is_file() or file.is_symlink() or file.suffix.lower() not in SUFFIXES:
            continue
        name=file.relative_to(root).as_posix()
        stat=file.stat()
        info={'bytes':stat.st_size,'mtime_ns':stat.st_mtime_ns}
        if with_hash:
            h=hashlib.sha256()
            with file.open('rb') as fd:
                for chunk in iter(lambda:fd.read(1024*1024),b''):
                    h.update(chunk)
            info['sha256']=h.hexdigest()
        new[name]=info
    keys=set(old)|set(new)
    added=sorted(set(new)-set(old))
    removed=sorted(set(old)-set(new))
    modified=sorted(k for k in keys & set(old) & set(new) if new[k] != old[k])
    unchanged=sorted(keys & set(old) & set(new)-set(modified))
    return {'root':str(root),'files':new}, {'added':added,'modified':modified,'removed':removed,'unchanged':unchanged,
                                           'limitations':['No semantic IP latest/previous calculation.','Default stat fingerprint may miss preserved-time changes.']}


def main(argv=None):
    p=argparse.ArgumentParser()
    p.add_argument('--root',required=True,type=Path)
    p.add_argument('--manifest',required=True,type=Path)
    p.add_argument('--dry-run',action='store_true')
    p.add_argument('--sha256',action='store_true',help='robust source byte change check (more expensive)')
    args=p.parse_args(argv)
    old=json.loads(args.manifest.read_text(encoding='utf-8')) if args.manifest.exists() else {}
    manifest,diff=scan(args.root,old,with_hash=args.sha256)
    print(safe_json_dump(diff))
    if not args.dry_run:
        args.manifest.parent.mkdir(parents=True,exist_ok=True)
        fd,tmp=tempfile.mkstemp(prefix='.sources-',dir=args.manifest.parent)
        try:
            with os.fdopen(fd,'w',encoding='utf-8') as out:
                out.write(safe_json_dump(manifest)+'\n')
            os.replace(tmp,args.manifest)
        finally:
            if os.path.exists(tmp): os.unlink(tmp)
    return 0

if __name__=='__main__':
    sys.exit(main())
