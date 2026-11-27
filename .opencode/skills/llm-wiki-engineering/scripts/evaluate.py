#!/usr/bin/env python3
"""Behavior test SCORING ONLY. It does not call any LLM/RAG.

Outputs reflect JSONL predictions supplied by an independent executor.
This script cannot assess semantic faithfulness of free-form answers.
"""
from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path
from wiki_common import safe_json_dump

STATUSES={'CONFIRMED','CONDITIONAL','CONFLICTED','UNKNOWN'}

def evaluate(cases_path:Path,preds_path:Path):
    data=json.loads(cases_path.read_text(encoding='utf-8'))
    cases=data.get('cases')
    if not isinstance(cases,list): raise ValueError('cases must be a list')
    predictions={}
    for i,line in enumerate(preds_path.read_text(encoding='utf-8').splitlines(),1):
        if not line.strip():continue
        obj=json.loads(line)
        if not obj.get('id') or obj['id'] in predictions:raise ValueError(f'prediction missing or duplicate id at line {i}')
        predictions[obj['id']]=obj
    seen=set(); records=[]
    for c in cases:
        cid=c.get('id')
        if not cid or cid in seen:raise ValueError(f'duplicate or missing case id {cid}')
        seen.add(cid)
        if c.get('expected_status') not in STATUSES:
            raise ValueError(f'bad gold status in {cid}')
        p=predictions.get(cid)
        if p is None:
            records.append({'id':cid,'result':'NOT_RUN','reason':'prediction missing'});continue
        correct_status=p.get('status')==c.get('expected_status')
        expected=set(c.get('required_source_ids',[]))
        actual=set(p.get('source_ids',[]))
        correct_sources=expected<=actual
        status='PASS_STRUCTURAL' if correct_status and correct_sources else 'FAIL'
        records.append({'id':cid,'result':status,'expected_status':c['expected_status'],
                        'predicted_status':p.get('status'), 'missing_sources':sorted(expected-actual)})
    extra=sorted(set(predictions)-seen)
    summary={'total':len(cases),'passed_structural':sum(x['result']=='PASS_STRUCTURAL' for x in records),
             'failed':sum(x['result']=='FAIL' for x in records),'not_run':sum(x['result']=='NOT_RUN' for x in records),'extra_predictions':extra}
    return {'summary':summary,'records':records,'limitations':['No model execution in this script.','No semantic faithfulness evaluation.','Prediction set may be a synthetic example.']}


def main(argv=None):
    ap=argparse.ArgumentParser()
    ap.add_argument('--cases',required=True,type=Path)
    ap.add_argument('--predictions',required=True,type=Path)
    args=ap.parse_args(argv)
    try:
        report=evaluate(args.cases,args.predictions)
    except (ValueError,OSError,json.JSONDecodeError) as e:
        print(safe_json_dump({'error':str(e)}),file=sys.stderr);return 2
    print(safe_json_dump(report))
    return 1 if report['summary']['failed'] or report['summary']['not_run'] else 0

if __name__=='__main__':
    sys.exit(main())
