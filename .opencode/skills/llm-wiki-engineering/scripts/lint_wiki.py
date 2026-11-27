#!/usr/bin/env python3
"""Static wiki lint: sources, claims, pages, local links, and index.

Semantic truth/authority/ACL/LLM behavior are OUT OF SCOPE; do not report
static PASS as an end-to-end knowledge validation.
"""
from __future__ import annotations
import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from wiki_common import load_json, parse_frontmatter, iter_pages, MD_LINK_RE, link_target, safe_json_dump

VALID_KINDS = {'fact','concept','decision','method','hypothesis'}
VALID_EPI = {'confirmed','inferred','hypothesis','unknown'}
VALID_LIFE = {'current','review_needed','superseded'}
VALID_PAGES = {'Project','Concept','Decision','Method'}


def lint(wiki: Path, source_base: Path | None = None) -> dict:
    wiki = wiki.resolve()
    if source_base is None and (wiki / "RELEASE_META.json").is_file():
        try:
            source_base = Path(json.loads((wiki / "RELEASE_META.json").read_text(encoding="utf-8"))["source_root"])
        except (ValueError, KeyError, OSError):
            source_base = wiki
    source_base = (source_base or wiki).resolve()
    issues = []
    def issue(severity, code, where, msg):
        issues.append({'severity':severity,'code':code,'where':str(where),'message':msg})
    if not wiki.is_dir():
        issue('ERROR','NO_WIKI',wiki,'Wiki directory missing')
        return {'status':'FAIL','summary':{'errors':1,'warnings':0},'issues':issues}
    if not (wiki / 'index.md').is_file():
        issue('ERROR','INDEX_MISSING','index.md','index.md missing')
    for file in ('sources.json','claims.json','SCHEMA.md'):
        if not (wiki / file).is_file():
            issue('ERROR','MISSING_FILE',file,'Required project file missing')
    try:
        sources = load_json(wiki/'sources.json','sources')
        claims = load_json(wiki/'claims.json','claims')
    except (ValueError,OSError,json.JSONDecodeError) as exc:
        issue('ERROR','BAD_DATA',wiki,str(exc))
        return finish(issues)
    # Source registry
    source_ids = set()
    source_map = {}
    for i,src in enumerate(sources):
        loc = f'sources.json#{i}'
        if not isinstance(src,dict):
            issue('ERROR','SOURCE_FORMAT',loc,'Source must be an object'); continue
        sid = src.get('source_id')
        if not isinstance(sid,str) or not sid:
            issue('ERROR','SOURCE_ID',loc,'source_id is required'); continue
        if sid in source_ids:
            issue('ERROR','DUP_SOURCE',loc,f'duplicate source_id {sid}')
        source_ids.add(sid); source_map[sid]=src
        if src.get('parse_status') not in {'complete','partial','failed','unknown','not_applicable'}:
            issue('WARN','PARSE_STATUS',loc,'Missing/invalid parse_status')
        if not src.get('acl'):
            issue('WARN','ACL_MISSING',loc,'Source ACL classification missing')
        path = src.get('path')
        if not path:
            issue('ERROR','SOURCE_PATH',loc,'path missing')
        elif path.startswith(('http://','https://','s3://','db://','git://')):
            issue('WARN','REMOTE_SOURCE',loc,'Remote source cannot be verified by local linter')
        else:
            target = (source_base/path).resolve()
            if not target.is_file():
                issue('ERROR','SOURCE_NOT_FOUND',loc,f'path missing: {path}')
    # Pages
    page_by_id = {}
    page_paths = set()
    for file in iter_pages(wiki):
        if file.is_symlink():
            issue('ERROR','PAGE_SYMLINK',file.name,'Symlink pages forbidden in local release'); continue
        text = file.read_text(encoding='utf-8')
        try:
            meta = parse_frontmatter(text)
        except ValueError as exc:
            issue('ERROR','FRONTMATTER',file.name,str(exc)); continue
        for field in ['id','type','title','confidence','lifecycle','last_reviewed']:
            if not meta.get(field):
                issue('ERROR','PAGE_FIELD',file.name,f'missing {field}')
        pid=meta.get('id','')
        if pid in page_by_id:
            issue('ERROR','DUP_PAGE_ID',file.name,f'duplicate page id {pid}')
        if pid:
            page_by_id[pid]=file
        if meta.get('type') not in VALID_PAGES:
            issue('WARN','PAGE_TYPE',file.name,'Unexpected page type')
        if meta.get('confidence') not in VALID_EPI:
            issue('ERROR','PAGE_CONFIDENCE',file.name,'Invalid confidence')
        if meta.get('lifecycle') not in VALID_LIFE:
            issue('ERROR','PAGE_LIFECYCLE',file.name,'Invalid lifecycle')
        page_paths.add(file.resolve())
        for link in MD_LINK_RE.findall(text):
            target=link_target(file,link)
            if target is not None and not target.is_file():
                issue('ERROR','BROKEN_LINK',file.name,f'broken link: {link}')
    # index links and orphan pages
    index_file=wiki/'index.md'
    indexed=set()
    if index_file.is_file():
        for link in MD_LINK_RE.findall(index_file.read_text(encoding='utf-8')):
            target=link_target(index_file,link)
            if target is not None:
                if not target.is_file():
                    issue('ERROR','BROKEN_INDEX_LINK','index.md',f'broken link: {link}')
                indexed.add(target)
    for page in page_paths-indexed:
        issue('WARN','ORPHAN_PAGE',page.name,'page absent from index.md')
    # Claims
    claim_ids=set(); dependencies={}; same_claims={}
    for i,cl in enumerate(claims):
        loc=f'claims.json#{i}'
        if not isinstance(cl,dict):
            issue('ERROR','CLAIM_FORMAT',loc,'Claim must be an object'); continue
        cid=cl.get('id')
        if not isinstance(cid,str) or not cid:
            issue('ERROR','CLAIM_ID',loc,'id missing'); continue
        if cid in claim_ids:
            issue('ERROR','DUP_CLAIM',loc,f'duplicate id {cid}')
        claim_ids.add(cid)
        if cl.get('page_id') not in page_by_id:
            issue('ERROR','PAGE_REF',loc,f'unknown page_id: {cl.get("page_id")}')
        if cl.get('kind') not in VALID_KINDS:
            issue('ERROR','CLAIM_KIND',loc,'invalid kind')
        if cl.get('epistemic_status') not in VALID_EPI:
            issue('ERROR','CLAIM_EPI',loc,'invalid epistemic_status')
        if cl.get('lifecycle') not in VALID_LIFE:
            issue('ERROR','CLAIM_LIFE',loc,'invalid lifecycle')
        if not isinstance(cl.get('scope'),dict) or not cl.get('scope',{}).get('project'):
            issue('ERROR','CLAIM_SCOPE',loc,'scope.project required')
        if not cl.get('observed_at'):
            issue('WARN','OBSERVED_AT',loc,'observed_at missing')
        if not isinstance(cl.get('statement'),str) or not cl.get('statement'):
            issue('ERROR','STATEMENT',loc,'statement required')
        evidence=cl.get('evidence',[])
        if not isinstance(evidence,list):
            issue('ERROR','EVIDENCE_FORMAT',loc,'evidence must be a list'); evidence=[]
        if cl.get('epistemic_status')=='confirmed' and cl.get('lifecycle')=='current' and not evidence:
            issue('ERROR','MISSING_EVIDENCE',loc,'confirmed/current requires evidence')
        if cl.get('epistemic_status') == 'confirmed' and cl.get('lifecycle') == 'current':
            supports = [e for e in evidence if isinstance(e,dict) and e.get('relation') in {'supports','verifies'}]
            if evidence and not supports:
                issue('ERROR','NO_SUPPORTING_EVIDENCE',loc,'confirmed/current has no supporting evidence, only context/contradictions')
        for e in evidence:
            if not isinstance(e,dict):
                issue('ERROR','EVIDENCE_FORMAT',loc,'evidence entry must be object'); continue
            sid=e.get('source_id')
            if sid not in source_ids:
                issue('ERROR','UNKNOWN_SOURCE',loc,f'unknown source {sid}')
            elif source_map.get(sid,{}).get('parse_status') in {'partial','failed','unknown'} and cl.get('epistemic_status')=='confirmed':
                issue('WARN','PARTIAL_SOURCE',loc,f'confirmed claim relies on {sid} with incomplete parse; verify locator')
            if sid in source_map and source_map[sid].get('source_kind') in {'llm_summary','wiki','model_answer'} and cl.get('epistemic_status')=='confirmed':
                issue('ERROR','SECONDARY_ONLY',loc,f'LLM/Wiki derivative {sid} is not an independent primary source')
            if not e.get('locator'):
                issue('ERROR','MISSING_LOCATOR',loc,f'no locator for {sid}')
            if e.get('relation') not in {'supports','contradicts','verifies','context'}:
                issue('WARN','EVIDENCE_RELATION',loc,'unrecognized evidence relation')
        dependencies[cid]=cl.get('depends_on',[]) if isinstance(cl.get('depends_on',[]),list) else []
        # obvious exact duplicate only; semantics need domain expert
        signature=(cl.get('statement'),json.dumps(cl.get('scope'),sort_keys=True,ensure_ascii=False))
        if signature in same_claims:
            issue('WARN','DUP_STATEMENT',loc,f'same text+scope as {same_claims[signature]}')
        same_claims[signature]=cid
    for cid,deps in dependencies.items():
        for dep in deps:
            if dep not in claim_ids:
                issue('ERROR','UNKNOWN_DEPENDENCY',cid,f'missing dependency {dep}')
    # cycles are warnings (some may be valid), check only claim dependencies
    visited=set(); active=set(); cycles=set()
    def walk(cid):
        if cid in active:
            cycles.add(cid); return
        if cid in visited:
            return
        active.add(cid)
        for dep in dependencies.get(cid,[]):
            if dep in dependencies:
                walk(dep)
        active.remove(cid); visited.add(cid)
    for cid in dependencies:
        walk(cid)
    for cid in sorted(cycles):
        issue('WARN','DEPENDENCY_CYCLE',cid,'claim dependency cycle; investigate self-referential evidence')
    return finish(issues, {'sources':len(sources),'pages':len(page_paths),'claims':len(claims)})


def finish(issues, counts=None):
    errors=sum(x['severity']=='ERROR' for x in issues)
    warnings=sum(x['severity']=='WARN' for x in issues)
    return {'status':'FAIL' if errors else 'PASS_WITH_WARNINGS' if warnings else 'PASS_STATIC_ONLY',
            'summary':{'errors':errors,'warnings':warnings,**(counts or {})},'issues':issues,
            'limitations':['Does not verify semantic truth, authority, source line support, enterprise ACL, or LLM retrieval.']}


def main(argv=None):
    ap=argparse.ArgumentParser()
    ap.add_argument('--wiki',type=Path,required=True)
    ap.add_argument('--json',action='store_true',help='machine-readable output')
    ap.add_argument('--strict',action='store_true',help='warnings also cause exit 1')
    args=ap.parse_args(argv)
    result=lint(args.wiki)
    print(safe_json_dump(result) if args.json else f'{result["status"]}: {result["summary"]}\n'+ '\n'.join(f'{x["severity"]} {x["code"]}: {x["where"]} {x["message"]}' for x in result['issues']))
    return 1 if result['summary']['errors'] or (args.strict and result['summary']['warnings']) else 0

if __name__=='__main__':
    sys.exit(main())
