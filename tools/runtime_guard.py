"""Explicit local guard; no automatic retry or session mutation."""
import argparse, json, os, subprocess, sys, signal

def actions(tokens, failures):
    if failures < 0 or (tokens is not None and tokens < 0): raise ValueError('negative counters')
    from pathlib import Path
    p=json.loads((Path(__file__).resolve().parents[1]/'.opencode/plugins/thinktank-runtime/policy.json').read_text())['context']
    w,k,c=p['profiles']['chief']
    context = ('UNKNOWN_CHECKPOINT_AT_BOUNDARY' if tokens is None else 'COMPACT_OR_HANDOFF' if tokens >= c else 'CHECKPOINT' if tokens >= k else 'WARN' if tokens >= w else 'CONTINUE')
    retry = 'STOP' if failures >= 3 else 'CHANGE_STRATEGY' if failures >= 2 else 'CONTINUE'
    return dict(context_action=context,retry_action=retry,allow_continue=context in ('CONTINUE','WARN') and retry=='CONTINUE')

def decision(tokens, failures):
    a=actions(tokens,failures)
    return a['retry_action'] if a['retry_action']!='CONTINUE' else a['context_action']

def preview(path, limit=4096):
    if not 128 <= limit <= 8192: raise ValueError('limit outside 128..8192')
    with open(path,'rb') as f:
        size=os.fstat(f.fileno()).st_size
        if size<=limit: data=f.read(limit).decode('utf-8','replace')
        else:
            half=(limit-32)//2
            head=f.read(half).decode('utf-8','ignore'); f.seek(-half,2)
            data=head+'\n[... omitted ...]\n'+f.read(half).decode('utf-8','ignore')
    return dict(path=str(path),bytes=size,truncated=size>limit,preview=data)

def emit(record, limit):
    # Bound actual serialized UTF-8 including newline; preserve status fields.
    while True:
        out=json.dumps(record,ensure_ascii=False,separators=(',',':'))
        if len(out.encode())+1<=limit: print(out); return
        s=record.get('preview','')
        if not s: raise ValueError('metadata exceeds output budget')
        n=len(s)//4
        record['preview']=s[:n]+'…'+s[-n:] if n else ''; record['truncated']=True

def main():
    p=argparse.ArgumentParser(); sub=p.add_subparsers(dest='mode',required=True)
    q=sub.add_parser('preview');q.add_argument('path');q.add_argument('--limit',type=int,default=4096)
    q=sub.add_parser('run');q.add_argument('--log',required=True);q.add_argument('--limit',type=int,default=4096);q.add_argument('--timeout',type=float);q.add_argument('command',nargs=argparse.REMAINDER)
    q=sub.add_parser('decide');q.add_argument('--tokens',type=int);q.add_argument('--failures',type=int,default=0);q.add_argument('--json',action='store_true')
    a=p.parse_args()
    if a.mode=='decide':
        print(json.dumps(actions(a.tokens,a.failures)) if a.json else decision(a.tokens,a.failures));return
    if not 128<=a.limit<=8192:p.error('invalid limit')
    if a.mode=='preview':emit(preview(a.path,a.limit),a.limit);return
    cmd=a.command[1:] if a.command[:1]==['--'] else a.command
    if not cmd or (a.timeout is not None and a.timeout<=0):p.error('invalid command or timeout')
    timed=False
    with open(a.log,'xb',opener=lambda path,flags:os.open(path,flags,0o600)) as f:
        proc=subprocess.Popen(cmd,stdout=f,stderr=subprocess.STDOUT,start_new_session=True)
        try:rc=proc.wait(timeout=a.timeout)
        except subprocess.TimeoutExpired:
            timed=True
            try:os.killpg(proc.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            proc.wait();rc=124
    emit(dict(preview(a.log,a.limit),exit_code=rc,timed_out=timed),a.limit)
    sys.exit(rc if rc>=0 else 128-rc)
if __name__=='__main__':main()
