"""Portable bounded preview and policy decisions; no OpenCode hook assumptions."""
import argparse, json, pathlib, subprocess, sys, os

def decision(tokens, failures):
    if failures >= 3:return 'STOP'
    if failures >= 2:return 'CHANGE_STRATEGY'
    if tokens is None:return 'UNKNOWN_CHECKPOINT_AT_BOUNDARY'
    if tokens >= 64000:return 'COMPACT_OR_HANDOFF'
    if tokens >= 48000:return 'CHECKPOINT'
    if tokens >= 32000:return 'WARN'
    return 'CONTINUE'

def preview(path, limit=4096):
    if not 128 <= limit <= 8192:raise ValueError('limit outside 128..8192')
    with open(path,'rb') as f: data=f.read(limit)
    return {'path':str(path),'bytes':os.stat(path).st_size,'truncated':os.stat(path).st_size>len(data),'preview':data.decode('utf-8','replace')}

def main():
    p=argparse.ArgumentParser();s=p.add_subparsers(dest='mode',required=True)
    q=s.add_parser('preview');q.add_argument('path');q.add_argument('--limit',type=int,default=4096)
    q=s.add_parser('run');q.add_argument('--log',required=True);q.add_argument('--limit',type=int,default=4096);q.add_argument('command',nargs=argparse.REMAINDER)
    q=s.add_parser('decide');q.add_argument('--tokens',type=int);q.add_argument('--failures',type=int,default=0)
    a=p.parse_args()
    if a.mode=='decide':print(decision(a.tokens,a.failures));return
    if a.mode=='preview':print(json.dumps(preview(a.path,a.limit),ensure_ascii=False));return
    if not 128<=a.limit<=8192:p.error('invalid limit')
    cmd=a.command[1:] if a.command[:1]==['--'] else a.command
    if not cmd:p.error('command required')
    # Exclusive log creation: never overwrite evidence. No shell interpolation.
    with open(a.log,'xb') as f:
        rc=subprocess.run(cmd,stdout=f,stderr=subprocess.STDOUT).returncode
    print(json.dumps(dict(preview(a.log,a.limit),exit_code=rc),ensure_ascii=False))
    sys.exit(rc if rc>=0 else 128-rc)
if __name__=='__main__':main()
