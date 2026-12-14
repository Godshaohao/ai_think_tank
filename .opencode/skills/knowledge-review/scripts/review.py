#!/usr/bin/env python3
"""Offline proposal structure/review helper. No approval or publication capability."""
import argparse
import hashlib
import json
import re
import sys
from pathlib import Path, PurePosixPath

SCHEMA = Path(__file__).resolve().parent.parent / 'schemas' / 'change-set.schema.json'


def load(path):
    def no_dups(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise ValueError('Duplicate key: ' + k)
            result[k] = v
        return result
    return json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=no_dups,
                      parse_constant=lambda v: (_ for _ in ()).throw(ValueError('Invalid constant: '+v)))


def digest(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def shape(value, spec, where='$'):
    """Validate only the schema keywords used by this bundled schema, not arbitrary JSON Schema."""
    types = spec.get('type', [])
    if isinstance(types, str):
        types = [types]
    checks = {'object': dict, 'array': list, 'string': str, 'boolean': bool, 'null': type(None)}
    if types and not any(isinstance(value, checks[t]) for t in types):
        raise ValueError(f'{where}: expected {types}')
    if 'enum' in spec and value not in spec['enum']:
        raise ValueError(f'{where}: invalid enum')
    if isinstance(value, str):
        if 'minLength' in spec and len(value.strip()) < spec['minLength']:
            raise ValueError(f'{where}: blank value')
        if 'pattern' in spec and not re.fullmatch(spec['pattern'], value):
            raise ValueError(f'{where}: invalid pattern')
    if isinstance(value, dict):
        properties = spec.get('properties', {})
        missing = set(spec.get('required', [])) - value.keys()
        extra = value.keys() - properties.keys()
        if missing or (extra and spec.get('additionalProperties') is False):
            raise ValueError(f'{where}: missing={sorted(missing)}, extra={sorted(extra)}')
        for k in properties.keys() & value.keys():
            shape(value[k], properties[k], where+'.'+k)
    if isinstance(value, list):
        if len(value) < spec.get('minItems', 0):
            raise ValueError(f'{where}: not enough items')
        for i, item in enumerate(value):
            shape(item, spec['items'], f'{where}[{i}]')


def relative_path(raw):
    p = PurePosixPath(raw)
    if (p.is_absolute() or not p.parts or '..' in p.parts or '\\' in raw or '\x00' in raw
            or p.as_posix() != raw or ':' in raw):
        raise ValueError('Unsafe/noncanonical relative path: '+repr(raw))
    return p


def ids(rows, name):
    found = {row['id']: row for row in rows}
    if len(found) != len(rows):
        raise ValueError('Duplicate '+name+' id')
    return found


def validate(d):
    shape(d, load(SCHEMA))
    relative_path(d['knowledge_root'])
    sources = ids(d['sources'], 'source')
    changes = ids(d['changes'], 'change')
    targets = ids(d['targets'], 'target')
    ids(d['acceptance'], 'acceptance')
    paths = [relative_path(t['path']) for t in targets.values()]
    if len(set(paths)) != len(paths):
        raise ValueError('Duplicate target path')
    def refs(values, known, label):
        if len(values) != len(set(values)) or not set(values) <= known.keys():
            raise ValueError('Invalid/duplicate reference: '+label)
    mapped, used_targets = set(), set()
    for c in changes.values():
        refs(c['sources'], sources, 'sources'); refs(c['targets'], targets, 'targets')
        refs(c['depends_on'], changes, 'depends_on')
        mapped.update(c['sources']); used_targets.update(c['targets'])
        if c['operation'] in ('UPDATE','SUPERSEDE') and not c['before']:
            raise ValueError('Missing before for '+c['id'])
        if c['operation'] in ('CREATE','UPDATE','SUPERSEDE','ADD_EVIDENCE') and not c['targets']:
            raise ValueError('Missing target for '+c['id'])
        if c['risk']=='AUTO' and (c['unknowns'] or c['inferences'] or c['operation'] in ('CONTRADICT','FLAG_REVIEW','SUPERSEDE')):
            raise ValueError('AUTO risk conflicts with unresolved/semantic change: '+c['id'])
        if c['operation']=='CONTRADICT' and c['risk']!='STOP':
            raise ValueError('Conflict requires STOP: '+c['id'])
    if mapped != {s['id'] for s in sources.values() if s['disposition']=='mapped'}:
        raise ValueError('Mapped source coverage mismatch')
    if used_targets != targets.keys():
        raise ValueError('Unused target')
    visiting, done = set(), set()
    def visit(cid):
        if cid in visiting: raise ValueError('Dependency cycle: '+cid)
        if cid in done: return
        visiting.add(cid)
        for dep in changes[cid]['depends_on']: visit(dep)
        visiting.remove(cid); done.add(cid)
    for cid in changes: visit(cid)
    for q in d['questions']:
        refs(q['change_ids'], changes, 'question change_ids')
        if q['blocking'] and any(changes[c]['risk']=='AUTO' for c in q['change_ids']):
            raise ValueError('AUTO with blocking question')
    covered = set()
    for a in d['acceptance']:
        refs(a['change_ids'], changes, 'acceptance change_ids')
        covered.update(a['change_ids'])
    for c in changes.values():
        if c['risk'] != 'AUTO' and c['operation'] not in ('NO_CHANGE','CONTRADICT','FLAG_REVIEW') and c['id'] not in covered:
            raise ValueError('Missing proposed behavior test: '+c['id'])
    return digest(d)


def check_base(d, root):
    validate(d)
    if d['base_revision']=='DEMO_ONLY': raise ValueError('Demo proposal cannot be used as live base')
    root = Path(root).resolve(strict=True)
    if not root.is_dir(): raise ValueError('Project root is not directory')
    for t in d['targets']:
        p = root
        for part in relative_path(t['path']).parts:
            p = p / part
            if p.is_symlink(): raise ValueError('Symlink target: '+str(p))
        if p.exists() and not p.is_file(): raise ValueError('Not a regular file: '+str(p))
        actual = hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else 'absent'
        if actual != t['before_sha256']: raise ValueError('Base mismatch: '+t['path'])
    return True


def render(d):
    h = validate(d)
    def txt(v):
        # Escape Markdown/HTML in untrusted data for a plain-text table or paragraph.
        s = str(v if v is not None else '（无旧声明）')
        for a,b in [('&','&amp;'),('<','&lt;'),('>','&gt;'),('\\','\\\\'),('|','\\|'),('`','\\`'),('*','\\*'),('_','\\_'),('[','\\['),(']','\\]'),('\n',' / '),('\r',' ')]: s=s.replace(a,b)
        return s
    def cell_list(values): return '；'.join(txt(v) for v in values) or '—'
    lines=['# 知识变更审查单（候选 / 未批准）','',f"主题：{txt(d['project'])} / {txt(d['topic'])}",f"提案：{txt(d['id'])}　基线：{txt(d['base_revision'])}",f'提案 SHA-256：`{h}`','',f"变更 {len(d['changes'])} 条；待确认 {len(d['questions'])} 项；STOP {sum(c['risk']=='STOP' for c in d['changes'])} 条。",'', '## 1. 原始输入及覆盖','', '| 来源 | 原话 | 定位 / 版本 | 处理 |','|---|---|---|---|']
    for s in d['sources']: lines.append('| '+' | '.join([txt(s['id']),txt(s['quote']),txt(s['locator'])+' / '+txt(s['revision']),txt(s['disposition'])+'：'+txt(s['reason'])])+' |')
    lines+=['','## 2. AI 理解及语义变化','','| ID / 操作 / 风险 | 原有含义 | 建议新含义 | 来源 / 范围 / 条件 | 例外 / AI 推断 / 未知 |','|---|---|---|---|---|']
    for c in d['changes']:
        lines.append('| '+' | '.join([txt(c['id'])+' / '+txt(c['operation'])+' / '+txt(c['risk']),txt(c['before']),txt(c['after']),cell_list(c['sources'])+'；'+txt(c['scope'])+'；'+cell_list(c['conditions']),'例外：'+cell_list(c['exceptions'])+'；推断：'+cell_list(c['inferences'])+'；未知：'+cell_list(c['unknowns'])])+' |')
    lines+=['','## 3. 待确认（阻塞项不得用于自动业务规则）','']
    for q in d['questions']:lines.append('- '+cell_list(q['change_ids'])+' · '+('阻塞' if q['blocking'] else '非阻塞')+'：'+txt(q['question']))
    if not d['questions']:lines.append('无已登记疑问（不代表语义已验证）。')
    lines+=['','## 4. 行为验收预期（未执行）','','| ID / 变更 | 场景 | 预期行为 | 禁止行为 | 证据要求 |','|---|---|---|---|---|']
    for a in d['acceptance']:lines.append('| '+' | '.join([txt(a['id'])+' / '+cell_list(a['change_ids']),txt(a['scenario']),txt(a['expected']),txt(a['forbidden']),txt(a['evidence_needed'])])+' |')
    lines+=['','## 5. 落实计划（未写入）','','| 目标 | 文件 | 基线 | 目的 |','|---|---|---|---|']
    for t in d['targets']:lines.append('| '+' | '.join(txt(t[k]) for k in ('id','path','before_sha256','purpose'))+' |')
    for c in d['changes']:lines.append('- '+txt(c['id'])+' → '+cell_list(c['targets'])+'；依赖：'+cell_list(c['depends_on']))
    lines+=['','## 6. 确认方式','','请按变更 ID 确认、修正或延期；部分确认需另生成提案重新核对摘要。','确认语义不等于授权写入、发布或发送实际报告。此文件仅是结构化提案的视图，不是审批凭据；静态校验不代表语义正确。','']
    return '\n'.join(lines)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('operation',choices=['validate','render','check-base'])
    p.add_argument('proposal'); p.add_argument('--out'); p.add_argument('--root')
    a=p.parse_args()
    try:
        d=load(a.proposal)
        if a.operation=='validate': print('STRUCTURE PASS; SHA256='+validate(d))
        elif a.operation=='render':
            content=render(d)
            if a.out:
                # Never overwrite an existing file, including a proposal.
                with Path(a.out).open('x',encoding='utf-8') as f:f.write(content)
                print('Rendered candidate review: '+a.out)
            else: print(content)
        else:
            if not a.root: raise ValueError('--root required')
            check_base(d,a.root); print('LISTED FILE HASHES PASS (not full base/approval check)')
    except (OSError,ValueError,KeyError,TypeError) as e:
        print('FAIL: '+str(e),file=sys.stderr); return 1
    return 0

if __name__=='__main__': sys.exit(main())
