#!/usr/bin/env python3
"""Apply a small reviewed patch to the canonical architecture JSON.

Supports set_element, set_relation, add_relation, remove_relation, set_content,
set_contract. Applies all operations to a copy, validates the entire result,
then atomically writes (with an optional backup) only if validation succeeds.
"""
from __future__ import annotations
import argparse
import copy
import json
import os
from pathlib import Path
from architecture import DEFAULT_MODEL,load,validate,ALLOWED_STATUSES

SAFE_ELEMENT_FIELDS={'name','summary','path','inputs','outputs','rule','status','evidence_ref','role','contract'}
SAFE_RELATION_FIELDS={'description','style'}
SAFE_CONTRACT_FIELDS={'filename','producer','consumers','purpose','fields','invariant'}


def apply_patch(source,patch):
    m=copy.deepcopy(source);changed=[]
    if patch.get('patch_version')!='architecture.patch.v1':raise ValueError('patch_version must be architecture.patch.v1')
    for i,op in enumerate(patch.get('operations',[])):
        kind=op.get('op')
        if kind=='set_element':
            id=op['id'];f=op['field'];v=op['value']
            if id not in m['elements'] or f not in SAFE_ELEMENT_FIELDS:raise ValueError(f'op {i}: invalid element/field')
            if f=='status' and v not in ALLOWED_STATUSES:raise ValueError(f'op {i}: invalid status')
            m['elements'][id][f]=v;changed.append(f'elements.{id}.{f}')
        elif kind=='set_relation':
            id=op['id'];f=op['field'];v=op['value']
            hits=[r for r in m['relationships'] if r['id']==id]
            if len(hits)!=1 or f not in SAFE_RELATION_FIELDS:raise ValueError(f'op {i}: relation not found or field not editable')
            hits[0][f]=v;changed.append(f'relationships.{id}.{f}')
        elif kind=='add_relation':
            r=op['relationship'];id=r['id']
            if any(x['id']==id for x in m['relationships']):raise ValueError(f'op {i}: relation ID already exists')
            m['relationships'].append(r);changed.append(f'relationships.+{id}')
        elif kind=='remove_relation':
            id=op['id'];before=len(m['relationships'])
            m['relationships']=[r for r in m['relationships'] if r['id']!=id]
            if len(m['relationships'])!=before-1:raise ValueError(f'op {i}: relation ID does not exist')
            changed.append(f'relationships.-{id}')
        elif kind=='set_content':
            f=op['field'];v=op['value']
            if f not in ('app_title','scenario_question','system_short','container_short'):raise ValueError(f'op {i}: unsupported content field')
            m['page_content'][f]=v;changed.append(f'page_content.{f}')
        elif kind=='set_contract':
            id=op['id'];f=op['field'];v=op['value']
            if id not in m['contract_details'] or f not in SAFE_CONTRACT_FIELDS:raise ValueError(f'op {i}: unsupported contract field')
            m['contract_details'][id][f]=v;changed.append(f'contract_details.{id}.{f}')
        else:raise ValueError(f'op {i}: unsupported patch op {kind!r}')
    errors,warnings=validate(m)
    if errors:raise ValueError('patched model failed validation:\n'+'\n'.join(errors))
    return m,changed,warnings


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('patch',type=Path)
    p.add_argument('--model',type=Path,default=DEFAULT_MODEL)
    p.add_argument('--dry-run',action='store_true',help='validate and show changes without writing')
    p.add_argument('--no-backup',action='store_true',help='skip .bak.json backup')
    a=p.parse_args()
    original=load(a.model);updated,changed,warnings=apply_patch(original,load(a.patch))
    print(json.dumps({'dry_run':a.dry_run,'changes':changed,'warnings':warnings},ensure_ascii=False,indent=2))
    if a.dry_run:return
    if not a.no_backup:
        backup=a.model.with_suffix('.bak.json')
        backup.write_text(json.dumps(original,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        print('backup:',backup)
    tmp=a.model.with_suffix('.tmp.json')
    tmp.write_text(json.dumps(updated,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    os.replace(tmp,a.model)
    print('saved:',a.model)

if __name__=='__main__':main()
