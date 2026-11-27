#!/usr/bin/env python3
"""Local keyword DEMO only. Not an ACL-filtering search backend or semantic RAG."""
from __future__ import annotations
import argparse
import json
import re
import sys
from pathlib import Path
from wiki_common import iter_pages,parse_frontmatter,safe_json_dump

TERM_RE=re.compile(r'[A-Za-z][\w.-]*|\d+[A-Za-z\w.-]*|[\u4e00-\u9fff]+')


def tokens(s):
    return list(dict.fromkeys(t.lower() for t in TERM_RE.findall(s) if len(t)>1))


def search(wiki:Path, query:str, top_k=5):
    terms=tokens(query)
    results=[]
    for file in iter_pages(wiki):
        if file.is_symlink(): continue
        text=file.read_text(encoding='utf-8')
        try: meta=parse_frontmatter(text)
        except ValueError: continue
        if meta.get('lifecycle')=='superseded':
            continue
        name=(meta.get('title','')+' '+file.name).lower()
        body=text.lower()
        score=sum(5 if term in name else 1 if term in body else 0 for term in terms)
        if score:
            results.append({'page_id':meta.get('id'), 'title':meta.get('title'), 'path':str(file),'score':score,'lifecycle':meta.get('lifecycle')})
    return sorted(results,key=lambda x:(-x['score'],x['path']))[:top_k]


def main(argv=None):
    ap=argparse.ArgumentParser()
    ap.add_argument('--wiki',required=True,type=Path)
    ap.add_argument('--query',required=True)
    ap.add_argument('--top-k',type=int,default=5)
    args=ap.parse_args(argv)
    print(safe_json_dump({'mode':'DEMO_LEXICAL_NOT_ACL_SAFE','query':args.query,'results':search(args.wiki,args.query,args.top_k)}))
    return 0

if __name__=='__main__':
    sys.exit(main())
