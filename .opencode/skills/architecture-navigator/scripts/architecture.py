#!/usr/bin/env python3
"""Architecture Navigator: editable JSON -> validated, deterministic, offline C4 HTML.
Dependencies: Python 3.9+ and Graphviz `dot` for rendering.
No network, no external CDN. The HTML is an output, never an authority.
"""
from __future__ import annotations
import argparse
import copy
import hashlib
import html
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
# Deterministic minimal DOT writer using only Python stdlib + the external `dot` binary.
# Avoids output differences caused by switching between optional Python graphviz packages.
from contextlib import contextmanager
class Digraph:
    def __init__(self,name='G',format='svg',_sub=False):
        self.name=name;self.format=format;self._sub=_sub;self.lines=[]
    @staticmethod
    def _quoted(v):
        v=str(v)
        return v if v.startswith('<') and v.endswith('>') else json.dumps(v,ensure_ascii=False)
    @classmethod
    def _attrs(cls,kwargs):
        return ','.join(k+'='+cls._quoted(v) for k,v in kwargs.items())
    def attr(self,kind=None,**kwargs):
        self.lines.append((kind+' ' if kind in ('node','edge','graph') else 'graph ')+ '['+self._attrs(kwargs)+'];')
    def node(self,name,**kwargs):self.lines.append(self._quoted(name)+' ['+self._attrs(kwargs)+'];')
    def edge(self,a,b,**kwargs):self.lines.append(self._quoted(a)+' -> '+self._quoted(b)+' ['+self._attrs(kwargs)+'];')
    @contextmanager
    def subgraph(self,name):
        child=Digraph(name,_sub=True)
        yield child
        self.lines.append('subgraph '+self._quoted(name)+' {\n'+'\n'.join(child.lines)+'\n}')
    def pipe(self,format='svg'):
        dot='digraph '+self._quoted(self.name)+' {\n'+'\n'.join(self.lines)+'\n}'
        proc=subprocess.run(['dot','-T'+format],input=dot.encode('utf-8'),capture_output=True,check=False)
        if proc.returncode:raise RuntimeError('Graphviz failed: '+proc.stderr.decode('utf-8',errors='replace'))
        return proc.stdout

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
TEMPLATE = ROOT / 'templates/studio_shell.html'
DEFAULT_MODEL = ROOT / 'examples/ai_lib_architecture.json'
ALLOWED_STATUSES = {'PROPOSED','VERIFIED','UNKNOWN','CONFIRMED_BUSINESS_RULE'}
STRUCTURE = {'Container':{'Software System'}, 'Component':{'Container'},'Code element':{'Component'}}


def load(path:Path)->dict:
    return json.loads(Path(path).read_text(encoding='utf-8'))


def normalize(obj):
    """Normalize dictionary keys; preserve array ordering (view order is intentional)."""
    if isinstance(obj,dict):return {k:normalize(obj[k]) for k in sorted(obj)}
    if isinstance(obj,list):return [normalize(v) for v in obj]
    return obj


def model_hash(m)->str:
    return hashlib.sha256(json.dumps(normalize(m),ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def validate(m:dict)->tuple[list[str],list[str]]:
    errors=[]; warnings=[]
    for key in ('elements','relationships','views','contracts','module_order','directory_tree','contract_details','code_view_notes'):
        if key not in m:errors.append(f'missing {key}')
    if errors:return errors,warnings
    E=m['elements']; R=m['relationships'];ids=set(E)
    if len(ids)!=len(E):errors.append('duplicated element ID')
    for key,e in E.items():
        if not re.fullmatch(r'[A-Za-z0-9_.:-]+',key):errors.append(f'{key}: invalid ID characters')
        if e.get('id')!=key:errors.append(f'{key}: id field differs from key')
        p=e.get('parent'); typ=e.get('typ')
        if p and p not in E:errors.append(f'{key}: parent {p} does not exist')
        elif typ in STRUCTURE:
            if not p:errors.append(f'{key}: {typ} requires parent')
            elif E[p].get('typ') not in STRUCTURE[typ]:errors.append(f'{key}: {typ} parent type invalid: {E[p].get("typ")}')
        if e.get('status')=='VERIFIED' and not e.get('evidence_ref'):
            errors.append(f'{key}: VERIFIED without evidence_ref')
        if e.get('status') and e['status'] not in ALLOWED_STATUSES and not e['status'].startswith('PROPOSED'):
            warnings.append(f'{key}: nonstandard status {e["status"]}')
        # catch cycles in parent tree
        seen={key}; q=p
        while q:
            if q in seen:errors.append(f'{key}: parent cycle detected');break
            seen.add(q);q=E.get(q,{}).get('parent')
    seen_edges=set();scopes=set()
    for r in R:
        rid=r.get('id');sc=r.get('scope','');scopes.add(sc)
        if rid in seen_edges:errors.append(f'edge ID collision {rid}')
        seen_edges.add(rid)
        for end in ['from_id','to_id']:
            if r.get(end) not in ids:errors.append(f'{rid}: {end}={r.get(end)} missing')
        if not rid or not sc:errors.append(f'relationship missing id/scope: {r}')
        if not r.get('description') and sc in ['C1','C2']:
            warnings.append(f'{rid}: C1/C2 edge lacks purpose')
    system_id=m.get('primary_system_id','ai_lib');runner=m.get('primary_container_id','runner')
    if system_id not in E or E[system_id].get('typ')!='Software System':errors.append('primary_system_id invalid')
    if runner not in E or E[runner].get('typ')!='Container':errors.append('primary_container_id invalid')
    for module in m['module_order']:
        if module not in E:errors.append(f'module {module} does not exist');continue
        if E[module].get('typ')!='Component' or E[module].get('parent')!=runner:
            errors.append(f'{module}: not a Component of {runner}')
        for sc in ('cluster_code_'+module,'C4_'+module):
            if sc not in scopes:warnings.append(f'{module}: no relationships for {sc}')
    expected=set(m['contracts'])
    if expected-set(m['contract_details']):errors.append('contracts missing details: '+','.join(sorted(expected-set(m['contract_details']))))
    for c in expected:
        if c not in E or E[c].get('typ')!='Data contract':errors.append(f'{c}: missing Data contract element')
    for item in m['directory_tree']:
        if item.get('ref') not in E:errors.append(f'tree {item.get("path")}: nonexistent ref {item.get("ref")}')
    # Model contains both a full C3 map and an external, corresponding C4 dependency.
    c3_pairs={(r['from_id'],r['to_id']) for r in R if r['scope']=='cluster_runner' and r['from_id'] in ids and r['to_id'] in ids}
    for module in m['module_order']:
        for r in R:
            if r['scope']!='C4_'+module:continue
            a,b=r['from_id'],r['to_id']
            if a not in E or b not in E:continue
            ap=E[a].get('parent');bp=E[b].get('parent')
            a3=ap if ap==module else a
            b3=bp if bp==module else b
            if a3!=module and b3!=module:errors.append(f'{r["id"]}: C4 cross-boundary edge lacks owning component')
            if (a3,b3) not in c3_pairs and a3 in m['module_order'] and b3 in m['module_order']:
                errors.append(f'{r["id"]}: missing C3 dependency {a3}->{b3}')
    for flow in ['flow_raw','flow_formal','flow_plugin']:
        links=[r for r in R if r['scope']==flow];outs=defaultdict(list)
        for r in links:outs[r['from_id']].append(r)
        for node in {r['from_id'] for r in links}|{r['to_id'] for r in links}:
            if node not in E:continue
            if E[node].get('typ')=='question':
                branches=outs[node]
                if len(branches)<2:errors.append(f'{flow}: {node} decision needs >=2 branches')
                if len(set(r.get('description','') for r in branches))!=len(branches) or any(not r.get('description') for r in branches):
                    errors.append(f'{flow}: {node} decision branches need distinct labels')
    for view in ['c1','c2','c3','flow_raw','flow_formal','flow_plugin','lineage','domain']:
        if view not in m['views']:errors.append(f'missing required view {view}')
    if system_id==runner:errors.append('system/container cannot be same')
    return sorted(set(errors)),sorted(set(warnings))


def dot_kind(e:dict, outside:bool=False)->dict:
    t=e.get('typ','')
    c={'shape':'box','style':'rounded,filled','fillcolor':'#F7F9FD','color':'#C9D7E8','fontcolor':'#203653'}
    if t=='Software System':c.update(fillcolor='#2457A4',color='#2457A4',fontcolor='#FFFFFF',penwidth='2')
    elif t=='Person':c.update(shape='ellipse',fillcolor='#FFF6E4',color='#D7AA63')
    elif t=='External System':c.update(fillcolor='#F0F2F6',color='#ADB8C8')
    elif t=='Container':c.update(fillcolor='#E4EFFD',color='#8BB3E7')
    elif t=='Data Store':c.update(shape='cylinder',style='filled',fillcolor='#E0F7F5',color='#84BBB4')
    elif t=='Component':c.update(fillcolor='#EAF3FF',color='#9EBCE5')
    elif t=='Code element':c.update(fillcolor='#F6F2FC',color='#C6B3DE')
    elif t=='Data contract':c.update(shape='note',style='filled',fillcolor='#ECF8EE',color='#8BC99D')
    elif t=='Domain object':c.update(fillcolor='#FFF5EA',color='#E8BF8D')
    elif t=='question':c.update(shape='diamond',style='filled',fillcolor='#FFF5DD',color='#E0B365')
    elif t in ('success','stop'):c.update(shape='ellipse',style='filled',fillcolor='#DFF2E7' if t=='success' else '#F9E6E5',color='#89BE9D' if t=='success' else '#DBA1A1')
    elif t in ('activity','Flow step'):c.update(fillcolor='#E8F0FF',color='#B1C6E9')
    elif t=='Artifact':c.update(shape='note',style='filled',fillcolor='#F1F7FC',color='#B5C9DF')
    if outside:c.update(style='rounded,dashed,filled',fillcolor='#F6F7F9',color='#9BAABC')
    return c


def node_label(e:dict, show_summary:bool=True)->str:
    name=html.escape(e.get('name','?'))
    typ=html.escape(e.get('typ','Architecture element'))
    summary=html.escape(str(e.get('summary','')))
    if len(summary)>48:summary=summary[:46]+'…'
    # Table labels provide consistent C4 type label and primary node title.
    parts=['<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="0" CELLPADDING="2">',
           f'<TR><TD><FONT POINT-SIZE="11"><B>{name}</B></FONT></TD></TR>',
           f'<TR><TD><FONT POINT-SIZE="8">[{typ}]</FONT></TD></TR>']
    if summary and show_summary:parts.append(f'<TR><TD><FONT POINT-SIZE="8">{summary}</FONT></TD></TR>')
    parts.append('</TABLE>');return '<' + ''.join(parts) + '>'


def build_svg(m:dict, key:str)->str:
    E,R=m['elements'],m['relationships']
    scope_sets = {
        'c1':['C1'], 'c2':['C2','cluster_ai_lib'], 'c3':['C3','cluster_runner'],
        'lineage':['data_lineage'], 'domain':['domain']
    }
    scopes = scope_sets.get(key,[key])
    if key.startswith('c4_'):
        module=key[3:];scopes=['cluster_code_'+module,'C4_'+module]
    edges=[r for r in R if r['scope'] in scopes]
    nodeids={r['from_id'] for r in edges}|{r['to_id'] for r in edges}
    if key=='c1':nodeids.add(m.get('primary_system_id','ai_lib'))
    if key=='c2':nodeids|={n for n,v in E.items() if v.get('parent')==m.get('primary_system_id','ai_lib')}
    if key=='c3':nodeids|={n for n,v in E.items() if v.get('parent')==m.get('primary_container_id','runner')}
    if key.startswith('c4_'):nodeids|={n for n,v in E.items() if v.get('parent')==key[3:]}
    direction=m.get('view_settings',{}).get(key,{}).get('rankdir', 'LR' if key.startswith('c4_') else 'TB')
    dot=Digraph(name=key, format='svg')
    dot.attr(rankdir=direction, bgcolor='transparent',splines='spline' if key=='c1' else 'polyline', pad='.3', nodesep='.38', ranksep='.65', compound='true', outputorder='edgesfirst', fontname='Arial')
    dot.attr('node',fontname='Arial',fontsize='11', margin='.16,.13', penwidth='1.5')
    dot.attr('edge',fontname='Arial',fontsize='9',color='#7590AD',fontcolor='#526B86',arrowsize='.65',penwidth='1.35')
    cluster_nodes=set()
    if key=='c2':cluster_nodes={i for i in nodeids if E[i].get('parent')==m.get('primary_system_id','ai_lib')}
    elif key=='c3':cluster_nodes={i for i in nodeids if E[i].get('parent')==m.get('primary_container_id','runner')}
    elif key.startswith('c4_'):cluster_nodes={i for i in nodeids if E[i].get('parent')==key[3:]}
    def add_node(g, id:str, cluster=False):
        e=E[id];parent=e.get('parent')
        outside=(key.startswith('c4_') and parent!=key[3:] and id!=key[3:]) or (key=='c3' and id not in cluster_nodes)
        params=dot_kind(e,outside=outside)
        g.node(id, label=node_label(e,show_summary=key not in ('c3','lineage','domain')),id='node_'+id,tooltip=html.escape(e.get('summary','')),**params)
    for id in sorted(nodeids-cluster_nodes):add_node(dot,id)
    if cluster_nodes:
        parent={'c2':m.get('primary_system_id','ai_lib'),'c3':m.get('primary_container_id','runner')}.get(key,key[3:] if key.startswith('c4_') else '')
        with dot.subgraph(name='cluster_'+key) as c:
            c.attr(label=' '+html.escape(E[parent].get('name',parent))+'  · boundary ',color='#89AFE0',fontcolor='#31619D',style='rounded,dashed',penwidth='2',fontsize='13',fontname='Arial',bgcolor='#FAFCFF',margin='19')
            for id in sorted(cluster_nodes):add_node(c,id,cluster=True)
    for r in sorted(edges,key=lambda x:x['id']):
        title=html.escape(r.get('description',''));attrs={'id':'edge_'+re.sub(r'[^a-zA-Z0-9_-]','_',r['id']),'tooltip':title}
        if title:attrs['label']=title[:22]+'…' if len(title)>23 else title
        if r.get('style')=='dashed':attrs['style']='dashed'
        if key.startswith('flow_') and E[r['from_id']].get('typ')=='question' and title:
            attrs.update(fontcolor='#9A6221',color='#C59455')
        dot.edge(r['from_id'],r['to_id'],**attrs)
    svg=dot.pipe(format='svg').decode('utf-8')
    # Remove XML declaration and DTD to keep HTML embed valid. Stable SVG graph ID.
    svg=svg[svg.find('<svg'):];svg=svg.replace('xmlns:xlink="http://www.w3.org/1999/xlink"','')
    return svg


def make_db(m:dict)->dict:
    E=m['elements']; R=m['relationships']
    modules=[];code={};contracts=[]
    for id in m['module_order']:
        e=E[id]
        modules.append([id,e['name'],e.get('summary',''),e.get('path',''),e.get('inputs',''),e.get('outputs',''),e.get('rule','')])
        kids=sorted([x for x,v in E.items() if v.get('parent')==id])
        links=[r for r in R if r['scope']=='cluster_code_'+id]
        ext=[r for r in R if r['scope']=='C4_'+id]
        external=sorted(set([x for r in ext for x in (r['from_id'],r['to_id']) if x not in kids]))
        code[id]={'items':[[n,E[n]['name'],E[n].get('summary','')] for n in kids],
                  'links':[[r['from_id'],r['to_id'],r.get('description','')] for r in sorted(links,key=lambda x:x['id'])],
                  'external':[[n,E[n]['name']] for n in external],
                  'extlinks':[[r['from_id'],r['to_id'],r.get('description','')] for r in sorted(ext,key=lambda x:x['id'])],
                  'note':m['code_view_notes'].get(id,'')}
    for id in m['contracts']:
        x=m['contract_details'][id]
        contracts.append([id,x['filename'],x['producer'],x['consumers'],x['purpose'],x['fields'],x['invariant']])
    keys=m['views']
    diagrams={v:build_svg(m,v) for v in keys}
    return {'diagrams':diagrams,'meta':E,'code':code,'modules':modules,
            'tree':[[x['path'],x['ref'],x['description']] for x in m['directory_tree']],
            'contracts':contracts,'model':m}


def build(m:dict, output:Path, template:Path=TEMPLATE)->dict:
    errors,warnings=validate(m)
    if errors:raise ValueError('MODEL INVALID:\n'+'\n'.join(errors))
    db=make_db(m)
    raw=json.dumps(db,ensure_ascii=False,sort_keys=True,separators=(',',':')).replace('</','<\\/').replace('<!--','<\\!--')
    shell=Path(template).read_text(encoding='utf-8')
    if shell.count('__ARCHITECTURE_DATA__')!=1:raise ValueError('Template must contain exactly one data slot')
    output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(shell.replace('__ARCHITECTURE_DATA__',raw),encoding='utf-8')
    return {'model_sha256':model_hash(m),'html_sha256':hashlib.sha256(output.read_bytes()).hexdigest(), 'views':len(db['diagrams']),'elements':len(m['elements']),'relationships':len(m['relationships']),'warnings':warnings}


def update_element(m:dict,node:str,field:str,value:str)->dict:
    if node not in m['elements']:raise ValueError(f'Unknown element ID {node}')
    if field not in ('name','summary','path','inputs','outputs','rule','status','evidence_ref','role','contract'):
        raise ValueError('Field not editable through CLI; edit JSON and validate instead')
    if field=='status' and value not in ALLOWED_STATUSES:raise ValueError('invalid status')
    m=copy.deepcopy(m);m['elements'][node][field]=value
    return m


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest='cmd',required=True)
    def add_model(x):x.add_argument('--model',type=Path,default=DEFAULT_MODEL)
    v=sub.add_parser('validate',help='Validate structure and relationships');add_model(v)
    b=sub.add_parser('build',help='Render all diagrams into single-file offline HTML');add_model(b);b.add_argument('--output',type=Path,default=ROOT/'examples/ai_lib_architecture.html')
    s=sub.add_parser('set-element',help='Edit node text by stable ID, validate, then save source JSON');add_model(s)
    s.add_argument('--id',required=True);s.add_argument('--field',required=True);s.add_argument('--value',required=True)
    sub.add_parser('help-edit',help='Show modification cookbook')
    args=p.parse_args(argv)
    if args.cmd=='help-edit':print('See references/editing.md');return 0
    m=load(args.model)
    if args.cmd=='set-element':
        updated=update_element(m,args.id,args.field,args.value)
        errors,warnings=validate(updated)
        if errors:print('\n'.join(errors),file=sys.stderr);return 2
        args.model.write_text(json.dumps(updated,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        print(f'Updated {args.id}.{args.field} in {args.model}')
        return 0
    errors,warnings=validate(m)
    if errors:
        print('VALIDATION FAILED\n'+'\n'.join('ERROR '+e for e in errors),file=sys.stderr)
        return 2
    if args.cmd=='validate':
        print('VALID: '+str(len(m['elements']))+' elements, '+str(len(m['relationships']))+' relationships, '+str(len(m['views']))+' views')
        for w in warnings:print('WARN '+w)
    else:
        r=build(m,args.output);print(json.dumps({'output':str(args.output),**r},ensure_ascii=False,indent=2))
    return 0

if __name__=='__main__':raise SystemExit(main())
